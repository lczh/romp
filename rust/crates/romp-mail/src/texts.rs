//! The mail service's texts, copied out of postal/postal_service.py. Written by scripts/mail_texts.py: change them there, then run it.

/// The file these are from (handoff::fingerprint): the one whose work this program does.
pub const FINGERPRINT: &str = "438136 20cdc7481b1d95d3";
pub const HOST: &str = "127.0.0.1";
pub const REPLY_HINT: &str = "To reply (only if you have something substantive to add, not just to acknowledge): romp mail send --kind delegate|coordinate|question <name> \"<text>\" — put the whole point in your first sentence.";
pub const NOT_RECORDED_TEXT: &str = "the send was not recorded (the message log could not be written), so it was not delivered — nothing is lost; retry";
pub const WHY_INBOX_UNREADABLE: &str = "inbox file unreadable, moved aside";
pub const WHY_CUT_AND_GONE: &str = "the session ended while the message was being handed over; it may not have been read";
pub const WHY_CUT_AND_AFAR: &str = "handing it over to the session's host was cut short and nothing says that it arrived; it may not have been read";
pub const REFUSAL_WHYS: [&str; 4] = ["not published: ", "not parked:", "outbox record unreadable, moved aside", "inbox file unreadable, moved aside"];
pub const RECALLED: &str = ".tmp-recalled";
pub const THREAD_REG_UNREADABLE: &str = "?";
pub const ISOLATION_SENDER: &str = "isolation: YOUR OWN mailbox is OFF. This session is in postal isolation (its mailbox icon is toggled off on its timeline lane), so it can't send OR receive any mail. This is NOT the recipient's mailbox — the recipient is fine; nothing was sent. To fix, ask the USER to toggle THIS session's mailbox back on in the timeline, then retry. When you relay this, say it's YOUR mailbox that's off, not theirs.";
pub const UNREADABLE_REG_SENDER: &str = "isolation: YOUR OWN mail is held because this session's record (its entry under the kernel's sdk/ directory) cannot be read, so the bus cannot tell what kind of session this is. Mail to and from it is held until the record is repaired. Nothing was sent, and this is final: do not route around it. Tell the user the session record cannot be read.";
pub const THREAD_MAIL_OFF_SENDER: &str = "isolation: YOUR OWN mail is OFF because this session is a COMMENT THREAD. A thread neither sends nor receives peer mail until the user breaks it out into a session of its own. Nothing was sent, and this is final: do not route around it (not the kernel's /send, not another session's mailbox, not a file drop). Answer in the thread, and leave mail to the session the thread belongs to. When you relay this, say the thread's mail is off until it is broken out.";
pub const WHY_CARRIED: &str = "already left for %s and can no longer be withdrawn";
pub const WHY_STOPPED_BEFORE_PUBLISH: &str = "not published: the mail service stopped before the message reached the inbox";
pub const TESTS_ROOT_MARK: &str = "romp-tests-";
pub const OWN_PORT_MARK: &str = "ROMP_POSTAL_HERMETIC";
pub const PUSH_SENTINEL: &str = "############################################";
pub const MCP_INSTRUCTIONS: &str = "Messaging peer romp sessions. A peer shares none of your context, only the bytes you send.\n\nMessage a peer only for something substantive: a question, information they need, or a result worth sharing. A message wakes the recipient and costs it a turn, so never send just to acknowledge, and stop once the exchange is done.\n\nWrite so the recipient can act from your first line:\n- Declare the message kind via the required `kind` parameter: delegate (the recipient owns this now), coordinate (aligning/heads-up, reply optional), or question (reply required).\n- First sentence is the whole point (the ask or conclusion), not how you got there.\n- Name things exactly: files by path, sessions by name. Mark verified vs. suspected, and whose ask it is.\n- End with the reply you need, or that none is. One point per message.\n\nBefore editing a shared repo, run list_agents and read peers' branches + working-notes (overlap only collides on the SAME branch), and publish yours with set_working. Resolve ownership by reading that state, never by messaging \"do you still own this?\": an idle peer's note may be stale, and a peer with no note holds nothing. Declare what you own in your first line. Never wake an idle session just to coordinate.\n\nAddressing is live-only: you can message only currently-live sessions (list_agents). Dead names error, with no parked mail or reviving. A session's stable id (the uuid in list_agents) also works as the recipient — rename-proof, unique by construction.\n\nA name is not guaranteed unique. When more than one live session answers to it the send is refused and the candidates are listed as `host:name`: pick one and resend rather than assuming the first. Your OWN name is refused outright, because a message there lands in your own inbox looking exactly like a reply from someone else. Your row in list_agents is the one marked `(you)`.\n\nAn isolation refusal is FINAL. A mailbox toggled off is a boundary the user drew: if send_message refuses for isolation, do NOT reroute the content through any other door (the kernel's /send route, shared files, another peer as relay). Report the refusal to the user and stop — only they lift the isolation.\n\nClaude Code ships its own cross-session messaging (SendMessage / ListAgents). For peer romp sessions, use these postal tools instead: postal mail declares a kind, is tracked until answered, respects the user's per-host trust boundaries, and is visible to them; a native cross-session send has none of that, so it is invisible to the user and unaccountable. Native SendMessage remains the right tool for your own subagents and teammates inside this session — just not for peer sessions.\n";
pub const USAGE: &str = "romp-postal-service — the Romp Postal Service\n  romp mail send <session> <text>   message a live romp session\n  romp mail inbox                   read + clear messages sent to this session\n  romp mail peek                    show messages without clearing them\n  romp mail agents                  list romp sessions (with branch + what they're working on)\n  romp mail working <text>          publish what you're working on (empty to clear)\n  romp mail sent                    show your sent messages + whether each was read\n  romp mail recall <to> [id]        unsend an unread message you sent to <to>\n  romp mail remote                  connect this (remote) machine to your laptop's bus (legacy scheme, ROMP_POSTAL_PEERS=0)\n(internal: serve | ensure | restart | mcp | drain --id <id> | wake --id <id>)";
/// The tools as `json.dumps` writes them.
pub const MCP_TOOLS: &str = "[{\"name\": \"send_message\", \"description\": \"Message a live romp session by name; it arrives at the end of the recipient's current turn. They share none of your context, so put the whole point in your first sentence. Live-only (see list_agents).\", \"inputSchema\": {\"type\": \"object\", \"properties\": {\"to\": {\"type\": \"string\", \"description\": \"recipient romp session name\"}, \"body\": {\"type\": \"string\", \"description\": \"message text\"}, \"kind\": {\"type\": \"string\", \"enum\": [\"delegate\", \"coordinate\", \"question\"], \"description\": \"what this message does: delegate = the recipient owns the work now; coordinate = aligning or a heads-up, reply optional; question = you need an answer\"}, \"tracked\": {\"type\": \"boolean\", \"description\": \"delegate only: a report-back handoff \\u2014 the work stays tracked under YOU as the one view, with the recipient's live progress; their copy files as its satellite. Omit for a plain handoff the recipient owns outright.\"}}, \"required\": [\"to\", \"body\", \"kind\"]}}, {\"name\": \"check_inbox\", \"description\": \"Read and clear any messages other romp sessions have sent you. Messages are also delivered automatically at the end of each turn, so you rarely need to call this.\", \"inputSchema\": {\"type\": \"object\", \"properties\": {}}}, {\"name\": \"list_agents\", \"description\": \"List live romp sessions you can message (yours marked), each with its git branch and working-note. Check before editing shared files to avoid collisions; discount a note flagged '(idle now, claim may be stale)' and never wake an idle peer to ask if it still owns a file.\", \"inputSchema\": {\"type\": \"object\", \"properties\": {}}}, {\"name\": \"set_working\", \"description\": \"Publish what you're working on (files/surface) so peers steer clear; your branch shows automatically. Empty text clears it (romp also auto-clears once your work is done and the session idles).\", \"inputSchema\": {\"type\": \"object\", \"properties\": {\"text\": {\"type\": \"string\", \"description\": \"short note, e.g. 'editing postal/postal_service.py + the drain hook'\"}}}}, {\"name\": \"check_sent\", \"description\": \"See your recently sent messages and whether each was read/acted on by the recipient yet, or is still pending \\u2014 instead of asking 'did you get it?'.\", \"inputSchema\": {\"type\": \"object\", \"properties\": {}}}, {\"name\": \"recall_message\", \"description\": \"Withdraw a message that is still here when the ask went moot: unread mail to a session on this machine, or mail to another machine that has not left for it yet (check_sent shows which). Give 'to' to withdraw your message(s) to them, or add 'id' (from check_sent) for one. Only your own; anything already read, or already on its way to another machine, is gone.\", \"inputSchema\": {\"type\": \"object\", \"properties\": {\"to\": {\"type\": \"string\", \"description\": \"recipient session name (or UUID) whose queued message(s) from you to cancel\"}, \"id\": {\"type\": \"string\", \"description\": \"optional specific message id (from check_sent) to recall just that one\"}}}}]";

// _self_id_why
pub const CODEX_BLANK: &str = "CODEX_THREAD_ID is set but empty, so this shell cannot be matched to a session";

// _codex_self_id
pub const CODEX_NO_REGISTRY: &str = "CODEX_THREAD_ID is set but %s does not exist, so this thread cannot be matched to a session";
pub const CODEX_REGISTRY_UNREAD: &str = "CODEX_THREAD_ID is set but %s could not be read (%s), so this thread cannot be matched to a session";
pub const CODEX_REGISTRY_NOT_JSON: &str = "CODEX_THREAD_ID is set but %s is not valid JSON (%s), so this thread cannot be matched to a session";
pub const CODEX_REGISTRY_NOT_OBJECT: &str = "CODEX_THREAD_ID is set but %s is not an object of sessions, so this thread cannot be matched";
pub const CODEX_MALFORMED_ROW: &str = "CODEX_THREAD_ID names a thread that a malformed row in %s claims (its key is not a session id); refusing to use it";
pub const CODEX_UNKNOWN: &str = "CODEX_THREAD_ID names a thread that %s has no session for";
pub const CODEX_ENDED: &str = "CODEX_THREAD_ID names a thread whose session has ended (only ended rows in %s)";
pub const CODEX_CLAIMED_TWICE: &str = "CODEX_THREAD_ID names a thread that %d live sessions in %s claim; refusing to guess which";

// _kernel_sessions_checked
pub const LISTING_REFUSED: &str = "kernel refused GET /sessions: HTTP %d %s (said once until the listing answers again; no session is ruled dead on it meanwhile)";
pub const LISTING_BACK: &str = "the kernel's session listing answers again (refused since %s)";

// _listing_unanswered
pub const LISTING_SAID: &str = "saying: \"%s\"";
pub const LISTING_NO_REASON: &str = "with HTTP %d and no reason";
pub const LISTING_REFUSED_WHY: &str = "the liveness source (the romp kernel) answered, but refused to list sessions, %s";
pub const LISTING_SILENT_WHY: &str = "the liveness source (the romp kernel) didn't answer — likely mid-restart";

// _kernel_post
pub const KERNEL_REFUSED_POST: &str = "kernel refused POST %s: HTTP %d %s";

// _kernel_get
pub const KERNEL_REFUSED_GET: &str = "kernel refused GET %s: HTTP %d %s";

// _session_flags_read
pub const FLAGS_FAULT: &str = "session-flags.json %s: %s";
pub const FLAGS_LAST_STAND: &str = "the last known flags stand until it reads again";
pub const FLAGS_NONE_KNOWN: &str = "no flags known yet, so mail is held for EVERY session (closed) until the file is written again";
pub const FLAGS_QUARANTINED: &str = "is missing with a quarantine sidecar beside it (the kernel moved torn bytes aside)";
pub const FLAGS_UNREAD: &str = "cannot be read (%s: %s)";

// _working_unconfirmed
pub const WORKING_NOT_CLEARED: &str = "Your 'working on' note may still be up: the service that keeps it did not confirm the removal (it may be restarting), so peers may still see it. Try again shortly.";
pub const WORKING_NOT_PUBLISHED: &str = "Your 'working on' note may not be published: the service that keeps it did not confirm it (it may be restarting), so peers may not see '%s'. Try again shortly.";

// _tl_append
pub const LOG_FAILED: &str = "timeline log %s: append failed (%s) — sends are refused until it writes again";
pub const LOG_BACK: &str = "timeline log %s writes again";

// _publish_new
pub const NO_HARD_LINKS: &str = "mail publish: hard links unavailable here (%s) — falling back to a checked rename";
pub const TEMP_STAYS: &str = "mail publish: %s is out but its temp could not be removed (%s)";

// _mark_pending
pub const MARKER_LEFT: &str = "mail-pending marker for %s left as it stands: its inbox cannot be read";

// _read_box
pub const INBOX_UNLISTED: &str = "inbox of %s cannot be listed (%s: %s)";
pub const INBOX_UNCLAIMED: &str = "inbox of %s cannot be claimed (%s)";
pub const MAIL_UNCLAIMED: &str = "inbox %s: %s cannot be claimed (%s); what cannot stays unread and holds up no other";

// format_inbox
pub const INBOX_HEAD: &str = "📬 New message(s) from your romp peers:";
pub const INBOX_DATE: &str = " (%s)";
pub const INBOX_PARKED: &str = "  ⏸ parked while you were offline — may be stale";
pub const INBOX_OWN: &str = "  (this is YOUR OWN message, arrived back in your inbox: not a reply)";
pub const MARK_ID: &str = "\n<!-- romp-msg-id: %s -->";
pub const MARK_KIND: &str = "\n<!-- romp-msg-kind: %s -->";
pub const INBOX_ROW: &str = "\n— from %s%s%s:\n%s%s";

// _from_disp
pub const FROM_NOBODY: &str = "an unidentified session";

// format_agents
pub const AGENTS_NONE: &str = "(no live romp sessions)";
pub const AGENT_YOU: &str = " (you)";
pub const AGENT_REMOTE: &str = " [remote]";
pub const AGENT_THREAD: &str = " (thread of %s)";
pub const AGENT_THREAD_ANY: &str = "a session here";
pub const AGENT_STALE: &str = "  (idle now — claim may be stale)";
pub const AGENT_ID: &str = " · %s";
pub const AGENT_BRANCH: &str = "  [%s]";
pub const AGENT_WORKING: &str = "  — %s%s";

// format_receipts
pub const SENT_NONE: &str = "No messages sent yet.";
pub const SENT_HEAD: &str = "Your recent sent messages:";
pub const SENT_READ: &str = "read %s";
pub const SENT_RECALLED: &str = "recalled %s";
pub const SENT_REFUSED: &str = "bounced %s — refused — %s";
pub const SENT_BOUNCED: &str = "bounced %s — undeliverable, returned to you";
pub const SENT_LEFT: &str = "left for %s %s — awaiting delivery confirmation · id %s";
pub const SENT_QUEUED: &str = "queued for relay to %s · id %s";
pub const SENT_PARKED_DOWN: &str = "parked for %s (unreachable) — delivers on reconnect · id %s";
pub const SENT_PARKED: &str = "parked for %s · id %s";
pub const SENT_DELIVERED: &str = "delivered %s (not read yet) · id %s";
pub const SENT_PENDING: &str = "pending (not read yet) · id %s";
pub const SENT_ROW: &str = "  → %-18s sent %s · %s%s";
pub const SENT_ON_BEHALF: &str = " · sent on your behalf";

// _http
pub const BUS_UNREACHED: &str = "can't reach the Romp Postal Service bus at %s (%s)";

// _refuse_loudly
pub const SERVICE: &str = "romp-postal-service: ";

// _test_root_signal
pub const TEST_BY_PYTEST: &str = "under a test (PYTEST_CURRENT_TEST is set)";
pub const TEST_BY_RUNNER: &str = "the state root %s is under a test runner's temporary directory";
pub const TEST_BY_TMP: &str = "the state root %s is under the temporary directory";

// _fixed_port_refusal
pub const PORT_IS_DEFAULT: &str = " ROMP_POSTAL_PORT names the machine's fixed port itself;";
pub const PORT_NOT_OWN: &str = " ROMP_POSTAL_PORT names %s, but not as this run's own (%s unset), so it is the machine's name inherited from the shell;";
pub const PORT_CHANGED: &str = " ROMP_POSTAL_PORT names %s, but this process read %d at import;";
pub const PORT_UNNAMED: &str = " no ROMP_POSTAL_PORT names a port of this run's own;";
pub const PORT_REFUSED: &str = "%s and%s refusing to bind the machine's fixed bus port %d. A hermetic bus names its own port (ROMP_POSTAL_PORT with %s=1, as the test runner and kernel_env set them), or runs client-only with peers off (ROMP_POSTAL_CLIENT_ONLY=1 and ROMP_POSTAL_PEERS=0) so it never starts one";

// _refuse_no_identity
pub const IDENTITY_BROKEN: &str = "[romp mail] %s\n[romp mail] this shell belongs to a Codex session whose identity did not resolve (the reason above); surface this to the user as a session-identity bug\n";

// cli_send
pub const KIND_WORDS: &str = "[romp mail] --kind must be delegate, coordinate, or question\n";
pub const FROM_WORD: &str = "[romp mail] --from must be one word (letters/digits/dash/underscore, <=32 chars)\n";
pub const TRACKED_ONLY: &str = "[romp mail] --tracked is for delegations only (add --kind delegate)\n";
pub const SEND_USAGE: &str = "usage: romp mail send [--kind delegate|coordinate|question] [--tracked] [--from <label>] <session> <text>\n";
pub const SEND_EMPTY: &str = "[romp mail] refusing to send an empty message\n";
pub const SEND_IDENTITY_BROKEN: &str = "[romp mail] %s\n[romp mail] cannot send: no session identity resolved (the reason above). This shell belongs to a Codex session, so the mail is refused, --from included: a label would sign a session's mail as a script's and hide the bug. Surface this to the user as a session-identity bug. A Codex session mails through its send_message tool, not this command (inside its sandbox this command is refused by design).\n";
pub const SEND_NO_IDENTITY: &str = "[romp mail] cannot send: no session identity resolved, and anonymous mail is refused (it arrives as an unplaceable ghost). Inside a romp session, surface this to the user as a session-identity bug (a Claude Code session is known by CLAUDE_CODE_SESSION_ID, a Codex session by CODEX_THREAD_ID; neither is set here). From a script or bare shell, pass --from <label> to send under an explicit name.\n";
pub const SENT_TO: &str = "delivered to '%s'";

// cli_inbox
pub const WHICH_SESSION: &str = "can't tell which session this is (are you in a romp session?)";

// cli_working
pub const NOT_A_SESSION: &str = "not in a romp session";
pub const WORKING: &str = "[romp mail] working: %s";
pub const CLEARED: &str = "(cleared)";

// cli_recall
pub const RECALL_USAGE: &str = "usage: romp mail recall <to> [id]\n";
pub const RECALL_READ: &str = "; they may already have read it";
pub const RECALL_KEPT: &str = "[romp mail] not recalled: the message to '%s' (id %s) %s%s";
pub const RECALL_DONE: &str = "[romp mail] recalled %d message(s) to '%s' before they were read";
pub const RECALL_NOTHING: &str = "[romp mail] nothing to recall (already read or delivered, or none queued to '%s')";

// _hook_box
pub const REGISTRY_UNREAD: &str = "the session registry %s could not be read (%s); hook id %s used as given";

// cli_drain
pub const DRAIN_INBOX_FAULT: &str = "Your mail could not be checked this turn; it waits unread and the next check retries.";
pub const DRAIN_NO_ANSWER: &str = "drain for %s: the mail service gave no answer: %s";
pub const DRAIN_UNREACHED: &str = "The mail service could not be reached this turn; your mail waits and the next check retries.";

// _mcp_no_identity
pub const MCP_IDENTITY_BROKEN: &str = "This session's own identity did not resolve (%s). This is a session-identity bug worth surfacing to the user.";
pub const MCP_NOT_A_SESSION: &str = "Not inside a romp session.";

// _mcp_call
pub const MCP_SEND_NEEDS: &str = "Need both 'to' and 'body'.";
pub const MCP_KIND_NEEDED: &str = "Need 'kind': one of delegate (the recipient owns the work now), coordinate (aligning/heads-up), or question (you need an answer).";
pub const MCP_SEND_NO_IDENTITY: &str = "Cannot send: this session's own identity did not resolve (%s), so the mail would arrive anonymously and the recipient could not place or answer it. This is a session-identity bug worth surfacing to the user.";
pub const MCP_NO_ID: &str = "no session id";
pub const MCP_TRACKED_BAD: &str = "Cannot send: %s. Pass a JSON boolean (tracked: true), not a string.";
pub const MCP_NOTE: &str = "Message to '%s': %s";
pub const MCP_QUESTION: &str = "Delivered to '%s' as a question — you are now recorded as waiting on their reply until they answer. If you don't actually need a reply, recall this message and resend it as coordinate.";
pub const MCP_TRACKED: &str = "Delivered to '%s' as a tracked handoff — they do the work, and it stays tracked under you as the one view with their live progress. You are NOT recorded as waiting; their completion checks it off.";
pub const MCP_DELEGATE: &str = "Delivered to '%s' as a handoff — they own it now; you are NOT recorded as waiting (the user 2026-08-15: ownership transferred is not a dependency). If you genuinely need their report before you can proceed, send a question instead.";
pub const MCP_DELIVERED: &str = "Delivered to '%s'.";
pub const MCP_INBOX_FAULT: &str = "Your inbox cannot be read right now; your mail waits unread and the next check retries.";
pub const MCP_INBOX_NO_ANSWER: &str = "check_inbox for %s: the mail service gave no answer: %s";
pub const MCP_INBOX_UNREACHED: &str = "The mail service could not be reached just now; your mail waits and the next check retries.";
pub const MCP_NO_MAIL: &str = "No new messages.";
pub const MCP_WORKING_NEEDS: &str = "set_working needs its `text` argument — nothing was changed. Pass text='' if you mean to clear your published note.";
pub const MCP_WORKING_CLEARED: &str = "Cleared your 'working on' note.";
pub const MCP_WORKING: &str = "Published — others see: working on '%s'.";
pub const MCP_RECALL_NEEDS: &str = "Give 'to' (the recipient) and/or 'id' to recall.";
pub const MCP_RECALL_NOTHING: &str = "Nothing to recall — no unread message from you matched (it was already read or delivered, or nothing's queued there).";
pub const MCP_RECALLED: &str = "Recalled %d message(s) before they were read:";
pub const MCP_RECALLED_ROW: &str = "  ✕ to %s: %s";
pub const MCP_KEPT_ROW: &str = "  ✗ NOT recalled — to %s (id %s): it %s%s. \"%s\"";
pub const MCP_UNKNOWN_TOOL: &str = "Unknown tool: %s";

// mcp
pub const MCP_NO_METHOD: &str = "method not found: %s";
pub const MCP_ERROR: &str = "mcp error on %s: %s";
pub const MCP_INTERNAL: &str = "internal error: %s";

// deliver
pub const HEADER_BREAKS: &str = "deliver to %s: line breaks neutralized in header value(s) %s";
pub const ALREADY_STANDS: &str = "a message with this id already stands in the recipient's inbox; refusing to replace it";
pub const NOT_PUBLISHED: &str = "deliver to %s: %s was not published (%s): refused, nothing recorded";
pub const SENDER_HOLDS: &str = "; the sender holds the text and retries until the inbox can be written";
pub const NOT_PLACED: &str = "the message could not be placed in the recipient's inbox (%s) — nothing was delivered; retry";
pub const READ_BEFORE_ROW: &str = "deliver to %s: %s was read before its row could be written; delivered, and the ledger has no record of it";
pub const STANDS_ROWLESS: &str = "deliver to %s: %s stands in the inbox without its row and could not be taken back (%s); delivered, and the ledger has no record of it";

// _refused_notice
pub const DASHBOARD_HEARS: &str = "the dashboard hears the mail service's notices again";
pub const DASHBOARD_MISSED: &str = "the dashboard could not be told (the kernel %s); the log and the ledger still carry it";
pub const NOTICE_REFUSED: &str = "refused the notice";
pub const NOTICE_UNANSWERED: &str = "did not answer";

// _say_refused_once
pub const REFUSED_KEPT: &str = "%s: %s was refused (%s) — kept for the next pass";

// _say_unreadable_once
pub const FILE_UNREADABLE: &str = "%s: %s is unreadable (errno %s: %s) and could not be moved aside: skipped and left in place; the rest is served";

// _mail_unreadable
pub const INBOX_OF: &str = "inbox %s";
pub const MAIL_ASIDE: &str = "%s could not be read (errno %s: %s); moved aside to %s; the sender's receipt reads refused";
pub const WITH_ERRNO: &str = "%s (errno %s)";

// _tell_moved_aside
pub const MAIL_FOR: &str = "mail for %s: %s";
pub const NOTICE_FAILED: &str = "the notice for %s could not be posted: %s";

// _say_inbox_unreadable_once
pub const INBOX_SKIPPED: &str = "%s; skipped until it can be listed";

// restore
pub const RESTORE_UNREADABLE: &str = "restore of %s for %s: its cur/ cannot be read; the claim stands where it is for the next sweep";
pub const RESTORE_FAILED: &str = "restore of %s for %s: the move back to new/ failed (%s); the claim stands for the next sweep";

// restore_stranded
pub const RESTORE_NEEDS: &str = "id and a list of message ids required";
pub const RESTORED_STRANDED: &str = "restore for %s: %d message(s) the kernel fed and lost (a connection rebuild stranded the turn) put back in new/ under their own ids for re-delivery: %s";
pub const RESTORE_HELD: &str = "restore for %s: %d message(s) could not be answered for (cur/ unreadable); held (mail-held/), neither put back nor re-fed, the retry loop puts them back once cur/ reads: %s";
pub const RESTORE_UNNAMED: &str = "%d message(s) could be neither put back nor noted; keep them";

// resolve_recipient
pub const TO_YOURSELF: &str = "'%s' is THIS session's own name. A message there lands in your OWN inbox looking exactly like a reply from someone else, so nothing was sent. Run list_agents: your own row is the one marked '(you)'. If you meant a peer that happens to share your name, address it as host:name.";
pub const HINT_TWO_HERE: &str = "Two sessions on this host answer to that name, so no address distinguishes them. Ask the user which they meant, or have one renamed.";
pub const AMBIGUOUS: &str = "'%s' is ambiguous: %d live sessions answer to it (%s). Nothing was sent. %s";
pub const TO_UNREADABLE: &str = "isolation: the RECIPIENT '%s' has a session record the bus cannot read; mail to it is held until the record is repaired. YOUR mailbox is fine; nothing was sent, and this is final.";
pub const TO_THREAD: &str = "isolation: the RECIPIENT '%s' is a COMMENT THREAD, and a thread's mail is OFF, both directions, until the user breaks it out into a session of its own. YOUR mailbox is fine; nothing was sent, and this is final. Mail the session the thread belongs to instead, or wait for the user to break the thread out.";
pub const TO_ISOLATED: &str = "isolation: the RECIPIENT '%s' has its mailbox OFF (it's in postal isolation — its mailbox icon is toggled off), so it can't receive mail right now. YOUR mailbox is fine; nothing was sent. It'll be reachable once the user toggles ITS mailbox back on.";
pub const NO_SESSION: &str = "no live romp session named '%s'";
pub const CANNOT_TELL: &str = "can't tell whether '%s' is live right now: %s. Nothing was sent, and this is NOT a claim that '%s' is dead. Retry shortly.";
pub const LOOKS_LIVE: &str = "'%s' looks live (its durable registry entry stands) but the session listing came back without it — likely a restart-settle blink. Nothing was sent, and this is NOT a claim that '%s' is dead. Retry shortly.";

// _push_disabled
pub const SENTINELS_UNREAD: &str = "the push sentinels under ~/.claude cannot be read: %s";
pub const SENTINELS_LAST: &str = "the last known answer stands (push %s) until they read again";
pub const SENTINELS_NONE: &str = "no answer known yet, so the push is off until they read";

// _sweep_orphans
pub const SWEEP_FAILED: &str = "the orphan sweep could not finish with %s: %s";

// _sweep_gone_doubts
pub const GIVE_UP_FAILED: &str = "mail in doubt for %s, which is gone, could not be given up: %s";

// _sweep_box
pub const UNDELIVERED: &str = "↩ UNDELIVERED — your message to '%s' was never read; that session has exited. Resend or route elsewhere.\nOriginal: %s";
pub const ORPHAN_SITE: &str = "orphan sweep";
pub const ORPHAN_NOTE: &str = "the bounce note for %s";
pub const ORPHAN_FAILED: &str = "bounce to %s failed: %s; the mail stays for the next sweep";
pub const NOT_REMOVED: &str = "bounced mail %s for %s could not be removed: %s";
pub const ORPHAN_WHY: &str = "recipient exited; unread mail destroyed by the orphan sweep";

// _tell_cut_and_gone
pub const MAY_NOT_HAVE_ARRIVED: &str = "↩ MAY NOT HAVE ARRIVED — your message to '%s': %s. Resend or route elsewhere if it matters.\nOriginal: %s";
pub const CUT_NOTE: &str = "the note for %s";

// _warn_stuck_mail
pub const STUCK_SITE: &str = "stuck-mail warning";
pub const STUCK_NOTE: &str = "the warning for %s";
pub const STUCK_FAILED: &str = "stuck-warn to %s failed: %s";
pub const BUS_NAME: &str = "Romp Postal Service";

// _stuck_warn_text
pub const HELD_UNREADABLE: &str = "↩ HELD — '%s' has a session record the bus cannot read; your message waits in its box until the record is repaired. Nothing to resend.\nOriginal: %s";
pub const HELD_THREAD: &str = "↩ HELD — '%s' is a comment thread, and a thread's mail is off until the user breaks it out. Your message waits in its box and lands the moment they do. Nothing to resend, and no other door: the refusal is final.\nOriginal: %s";
pub const STILL_UNDELIVERED: &str = "↩ STILL UNDELIVERED — '%s' is live but hasn't read your message after %d min; it may be stuck. Check on it or resend.\nOriginal: %s";

// format_push
pub const PUSH_PARKED: &str = " · ⏸ parked (you were offline)";
pub const PUSH_HEAD: &str = "## 📬 from %s · %s%s";
pub const PUSH_ID: &str = "<!-- romp-msg-id: %s -->";
pub const PUSH_KIND: &str = "<!-- romp-msg-kind: %s -->";
pub const PUSH_REPLY_TOOL: &str = "(to reply, only if substantive: the send_message tool, kind delegate|coordinate|question, to %s)";
pub const PUSH_REPLY: &str = "(to reply, only if substantive: romp mail send --kind delegate|coordinate|question %s \"...\")";

// _bounce_oversize
pub const OVERSIZE_WHY: &str = "your message is %d bytes as delivered, over the %d-byte limit for delivery into a session";
pub const OVERSIZE_FROM: &str = "romp-postal";
pub const OVERSIZE_NOTE: &str = "undeliverable to '%s': %s. Send a shorter message, or write the text to a file and send its path. (The message is not echoed here because of its size.)";
pub const OVERSIZE_NOT_BACK: &str = "push to %s: the oversize message %s could not be put back (cur/ unreadable); its claim is held for the retry loop";
pub const OVERSIZE_SITE: &str = "oversize bounce";
pub const OVERSIZE_NOTE_FOR: &str = "the note for %s";
pub const OVERSIZE_BOUNCED: &str = "push to %s: message %s is %d bytes, over the %d-byte /deliver limit; bounced to its sender %s";
pub const OVERSIZE_HELD: &str = "push to %s: the oversize message %s could not be put back (cur/ unreadable); its claim is held";
pub const OVERSIZE_WAITS: &str = "push to %s: message %s is %d bytes, over the %d-byte /deliver limit, and has no local sender to bounce to; it waits in new/ for the turn-end drain";

// _doubt_read
pub const DOUBT_UNREAD: &str = "mail in doubt for %s: its record cannot be read (%s); asked about once it reads";
pub const DOUBT_DAMAGED: &str = "mail in doubt for %s: %d entries of its record are no message ids and are passed over";

// _doubt_write
pub const DOUBT_UNWRITTEN: &str = "mail in doubt for %s: its record could not be written (%s)";

// _ask_about_doubt
pub const DOUBT_ANSWERED: &str = "push to %s: %d message(s) in doubt answered as taken%s";
pub const DOUBT_NOT_TAKEN: &str = "; %d not taken, restored for the drain backstop%s";
pub const DOUBT_HELD: &str = "; %d held for the retry loop (cur/ unreadable)";
pub const DOUBT_PASSED: &str = "mail in doubt for %s: %s cannot be read in cur/; it is passed over until it can";

// _push
pub const NO_KERNEL: &str = "kernel unreachable";
pub const NO_ANSWER: &str = "no answer from the kernel";
pub const EARLIER_POST: &str = "an earlier post of it still in the kernel";
pub const ANSWERED_HTTP: &str = "kernel answered HTTP %s";
pub const NOT_INJECTED: &str = "not injected";
pub const DEFERRED: &str = "push to %s deferred (%s); %d msg(s) restored for the drain backstop%s%s%s";
pub const AFTER_LANDED: &str = " after %d landed";
pub const KEPT_CLAIMED: &str = "; %d kept claimed until the kernel answers for them";
pub const NOT_ANSWERED_FOR: &str = "; %d could not be answered for (cur/ unreadable), held for the retry loop";
pub const PUSH_ERROR: &str = "push error for %s: %s";

// _wake_when_ready
pub const WAKE_FAILED: &str = "wake wait failed for %s: %s";

// _as_bool
pub const NOT_A_BOOL: &str = "'%s' must be true or false, got %s";

// _body
pub const BODY_CHUNKED: &str = "Transfer-Encoding is not accepted; send the body with a Content-Length";
pub const BODY_TWO_LENGTHS: &str = "body could not be read: more than one Content-Length header";
pub const BODY_BAD_LENGTH: &str = "body could not be read: Content-Length %s is an invalid literal for a byte count (decimal digits only)";
pub const BODY_TOO_LARGE: &str = "request body of %d bytes exceeds the %d-byte limit";
pub const BODY_LATE: &str = "body could not be read: %d bytes announced, not all of it arrived within %g s";
pub const BODY_SHORT: &str = "body could not be read: read %d of the %d bytes Content-Length announced";
pub const BODY_NOT_OBJECT: &str = "body must be a JSON object, got %s";

// do_GET
pub const TOKEN_REQUIRED: &str = "token required (serve token, loopback included — ~/.local/state/romp/serve-token)";
pub const CANNOT_LIST: &str = "can't tell which sessions are live right now: %s. This is NOT a claim that there are none. Retry shortly.";
pub const BAD_ID: &str = "missing or invalid id";
pub const NOT_FOUND: &str = "not found";

// do_POST
pub const BAD_JSON: &str = "bad json";
pub const NO_SENDER: &str = "sender identity required: this send carried no from_id, so it would arrive as mail 'from unknown' that the recipient cannot place or answer. The sender should know its own session id — fix that resolution and resend.";
pub const ALREADY_RELAYED: &str = "already relayed to %s";
pub const NO_FROM_ID: &str = "missing from_id";

// _write_port_record
pub const PORT_UNRECORDED: &str = "the port record could not be written (%s); the kernel falls back to ROMP_POSTAL_PORT";

// _monitor
pub const NOBODY_LEFT: &str = "no romp clients remain (and no local kernel); shutting down";

// _restart_self
pub const SOURCE_CHANGED: &str = "source changed on disk — re-exec'ing into the new code (pid %d)";

// _hold_claim
pub const CLAIM_UNRECORDED: &str = "held claim %s for %s: the marker could not be written (%s); the claim stands in cur/ unrecorded";

// _retry_held
pub const CLAIM_BACK: &str = "held claim %s for %s put back in new/ (cur/ reads again)";
pub const CLAIMS_UNWRITTEN: &str = "held claims marker for %s could not be rewritten (%s)";

// _retry_pending
pub const DOUBT_NOT_BACK: &str = "mail in doubt for %s could not be put back: %s";

// _retry_loop
pub const RETRY_FAILED: &str = "the retry pass failed: %s: %s";

// _reconcile_markers
pub const RECONCILE_FAILED: &str = "marker reconcile failed: %s";

// _rebuild_rows_for_rowless_mail
pub const ROWLESS_STAYS: &str = "mail %s for %s stands in the inbox with no record of it and its row could not be written at start; it stays for the next start";
pub const ROWLESS_MENDED: &str = "mail %s for %s stood in the inbox with no record of it (the restart cut the delivery between the publish and the row); sent row written at start from its headers (a tracked flag or a user-ask record lived only on the row and cannot be recovered)";

// _sweep_unfinished_writes
pub const TEMP_UNKNOWN: &str = "unfinished mail %s for %s left at start: its inbox cannot be read, so whether it was published is unknown";
pub const TEMP_KEPT: &str = "unfinished mail %s for %s could not be removed (%s)";
pub const TEMP_OF_PUBLISHED: &str = "unfinished mail %s for %s removed at start; the message itself had reached the inbox (a temp its publish could not remove), its ledger left alone";
pub const TEMP_REMOVED: &str = "unfinished mail %s for %s removed at start%s";
pub const TEMP_CLOSED: &str = "; its sent row stood with no message published, now closed as refused";
pub const START_REMOVED: &str = "%d unfinished mail write(s) from before the restart removed; %d sender receipt(s) now read refused";
pub const START_STANDING: &str = "%d of them the temp of a message that had reached the inbox, its ledger left alone";
pub const START_RECOVERED: &str = "%d delivered message(s) stood in an inbox with no sent row (the restart cut the delivery after the publish); each has its row now";
pub const START_NOTICE: &str = "mail service start: %s (the log names each)";

// serve
pub const ALREADY_RUNNING: &str = "bus already running on %d (%s)";
pub const NOT_SORTED: &str = "the mail the last bus had in hand could not be sorted: %s: %s";
pub const BUS_UP: &str = "bus up on %s (pid %d)";

// peer_update
pub const PEER_NEEDS_TRUST: &str = "host and trust (trusted|directed|isolated) required";
pub const PEER_NEEDS_PORT: &str = "host and port required";

// self_host
pub const HOST_UNSAFE: &str = "self_host: kernel hostname %r fails path-safety; declaring %r to peers instead (fix the machine's hostname to control the name)";
pub const HOST_ENV_UNSAFE: &str = "self_host: ROMP_POSTAL_HOST=%r is not usable as a machine name (letters, digits, dots, hyphens or underscores, starting with a letter or digit, at most 128 characters); declaring %r to peers instead. Fix or unset ROMP_POSTAL_HOST to control the name.";

// readbox_put
pub const RECEIPT_UNSAFE: &str = "readbox_put: refusing unsafe host/mid %r/%r";
pub const RECEIPT_UNWRITTEN: &str = "readbox_put %s/%s: the receipt could not be written (%s) — not parked";

// peer_seen_add
pub const SEEN_UNWRITTEN: &str = "peer-seen append failed: %s";

// quarantine_decide
pub const HOLDS_NOTHING_FOR: &str = "this bus holds nothing for session %s, which is not one of this machine's: is the kernel dialing its own bus? (its port record is STATE/postal/postal-port)";
pub const NOT_HELD: &str = "no held message '%s'";
