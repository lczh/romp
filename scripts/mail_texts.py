#!/usr/bin/env python3
"""Copy the mail service's texts out of postal/postal_service.py into rust/crates/romp-mail/src/texts.rs, so both programs say
the same words. Run it after changing one of them there; tests/test_romp_mail_texts.py fails until it has been run.

A module constant is listed in CONSTANTS and comes over under its own name. A text inside a function is listed in INLINE by the function and by
how it begins, which must fit one text of that function and no other; a $ stands for its end. %s and %d stay as they are: py::fill fills them.

The file's fingerprint comes over with them. Beside a postal_service.py with another one the Rust program does nothing itself
(handoff::is_in_step), so after any change there, whatever it is: look whether the Rust program must change too, run this, build."""
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "postal" / "postal_service.py"
TARGET = ROOT / "rust" / "crates" / "romp-mail" / "src" / "texts.rs"

CONSTANTS = ("HOST", "REPLY_HINT", "NOT_RECORDED_TEXT", "WHY_INBOX_UNREADABLE", "WHY_CUT_AND_GONE", "WHY_CUT_AND_AFAR", "REFUSAL_WHYS", "RECALLED", "THREAD_REG_UNREADABLE",
             "ISOLATION_SENDER", "UNREADABLE_REG_SENDER", "THREAD_MAIL_OFF_SENDER", "WHY_CARRIED", "WHY_STOPPED_BEFORE_PUBLISH", "TESTS_ROOT_MARK", "OWN_PORT_MARK", "PUSH_SENTINEL",
             "MCP_INSTRUCTIONS", "USAGE")

INLINE = {
    "_self_id_why": {"CODEX_BLANK": "CODEX_THREAD_ID is set but empty"},
    "_codex_self_id": {"CODEX_NO_REGISTRY": "CODEX_THREAD_ID is set but %s does not exist",
                       "CODEX_REGISTRY_UNREAD": "CODEX_THREAD_ID is set but %s could not be read",
                       "CODEX_REGISTRY_NOT_JSON": "CODEX_THREAD_ID is set but %s is not valid JSON",
                       "CODEX_REGISTRY_NOT_OBJECT": "CODEX_THREAD_ID is set but %s is not an object",
                       "CODEX_MALFORMED_ROW": "CODEX_THREAD_ID names a thread that a malformed row",
                       "CODEX_UNKNOWN": "CODEX_THREAD_ID names a thread that %s has no session",
                       "CODEX_ENDED": "CODEX_THREAD_ID names a thread whose session has ended",
                       "CODEX_CLAIMED_TWICE": "CODEX_THREAD_ID names a thread that %d live"},
    "_kernel_sessions_checked": {"LISTING_REFUSED": "kernel refused GET /sessions", "LISTING_BACK": "the kernel's session listing answers"},
    "_listing_unanswered": {"LISTING_SAID": "saying: ", "LISTING_NO_REASON": "with HTTP %d", "LISTING_REFUSED_WHY": "the liveness source (the romp kernel) answered",
                            "LISTING_SILENT_WHY": "the liveness source (the romp kernel) didn't"},
    "_kernel_post": {"KERNEL_REFUSED_POST": "kernel refused POST"},
    "_kernel_get": {"KERNEL_REFUSED_GET": "kernel refused GET"},
    "_session_flags_read": {"FLAGS_FAULT": "session-flags.json %s", "FLAGS_LAST_STAND": "the last known flags stand", "FLAGS_NONE_KNOWN": "no flags known yet",
                            "FLAGS_QUARANTINED": "is missing with a quarantine", "FLAGS_UNREAD": "cannot be read"},
    "_working_unconfirmed": {"WORKING_NOT_CLEARED": "Your 'working on' note may still", "WORKING_NOT_PUBLISHED": "Your 'working on' note may not"},
    "_tl_append": {"LOG_FAILED": "timeline log %s: append failed", "LOG_BACK": "timeline log %s writes again"},
    "_publish_new": {"NO_HARD_LINKS": "mail publish: hard links", "TEMP_STAYS": "mail publish: %s is out"},
    "_mark_pending": {"MARKER_LEFT": "mail-pending marker for"},
    "_read_box": {"INBOX_UNLISTED": "inbox of %s cannot be listed", "INBOX_UNCLAIMED": "inbox of %s cannot be claimed", "MAIL_UNCLAIMED": "inbox %s: %s cannot"},
    "format_inbox": {"INBOX_HEAD": "\U0001F4EC New message(s)", "INBOX_DATE": " (%s)", "INBOX_PARKED": "  ⏸ parked while", "INBOX_OWN": "  (this is YOUR OWN message",
                     "MARK_ID": "\n<!-- romp-msg-id", "MARK_KIND": "\n<!-- romp-msg-kind", "INBOX_ROW": "\n— from "},
    "_from_disp": {"FROM_NOBODY": "an unidentified session"},
    "format_agents": {"AGENTS_NONE": "(no live romp sessions)", "AGENT_YOU": " (you)", "AGENT_REMOTE": " [remote]", "AGENT_THREAD": " (thread of",
                      "AGENT_THREAD_ANY": "a session here", "AGENT_STALE": "  (idle now", "AGENT_ID": " · %s", "AGENT_BRANCH": "  [%s]", "AGENT_WORKING": "  — %s%s"},
    "format_receipts": {"SENT_NONE": "No messages sent yet.", "SENT_HEAD": "Your recent sent messages:", "SENT_READ": "read %s", "SENT_RECALLED": "recalled %s",
                        "SENT_REFUSED": "bounced %s — refused", "SENT_BOUNCED": "bounced %s — undeliverable", "SENT_LEFT": "left for %s", "SENT_QUEUED": "queued for relay",
                        "SENT_PARKED_DOWN": "parked for %s (unreachable)", "SENT_PARKED": "parked for %s ·", "SENT_DELIVERED": "delivered %s",
                        "SENT_PENDING": "pending (not read yet)", "SENT_ROW": "  → %-18s", "SENT_ON_BEHALF": " · sent on your behalf"},
    "_http": {"BUS_UNREACHED": "can't reach the Romp Postal Service bus at"},
    "_refuse_loudly": {"SERVICE": "romp-postal-service: "},
    "_test_root_signal": {"TEST_BY_PYTEST": "under a test (PYTEST_CURRENT_TEST", "TEST_BY_RUNNER": "the state root %s is under a test runner",
                          "TEST_BY_TMP": "the state root %s is under the temporary"},
    "_fixed_port_refusal": {"PORT_IS_DEFAULT": " ROMP_POSTAL_PORT names the machine's fixed port", "PORT_NOT_OWN": " ROMP_POSTAL_PORT names %s, but not as",
                            "PORT_CHANGED": " ROMP_POSTAL_PORT names %s, but this process", "PORT_UNNAMED": " no ROMP_POSTAL_PORT names", "PORT_REFUSED": "%s and%s refusing to bind"},
    "_refuse_no_identity": {"IDENTITY_BROKEN": "[romp mail] %s\n[romp mail] this shell"},
    "cli_send": {"KIND_WORDS": "[romp mail] --kind must", "FROM_WORD": "[romp mail] --from must", "TRACKED_ONLY": "[romp mail] --tracked is", "SEND_USAGE": "usage: romp mail send",
                 "SEND_EMPTY": "[romp mail] refusing to send an empty", "SEND_IDENTITY_BROKEN": "[romp mail] %s\n[romp mail] cannot send",
                 "SEND_NO_IDENTITY": "[romp mail] cannot send: no session identity resolved, and", "SENT_TO": "delivered to '%s'"},
    "cli_inbox": {"WHICH_SESSION": "can't tell which session"},
    "cli_working": {"NOT_A_SESSION": "not in a romp session", "WORKING": "[romp mail] working", "CLEARED": "(cleared)"},
    "cli_recall": {"RECALL_USAGE": "usage: romp mail recall", "RECALL_READ": "; they may already", "RECALL_KEPT": "[romp mail] not recalled",
                   "RECALL_DONE": "[romp mail] recalled", "RECALL_NOTHING": "[romp mail] nothing to recall"},
    "_hook_box": {"REGISTRY_UNREAD": "the session registry %s"},
    "cli_drain": {"DRAIN_INBOX_FAULT": "Your mail could not be checked", "DRAIN_NO_ANSWER": "drain for %s", "DRAIN_UNREACHED": "The mail service could not be reached"},
    "_mcp_no_identity": {"MCP_IDENTITY_BROKEN": "This session's own identity did not resolve", "MCP_NOT_A_SESSION": "Not inside a romp session."},
    "_mcp_call": {"MCP_SEND_NEEDS": "Need both", "MCP_KIND_NEEDED": "Need 'kind'", "MCP_SEND_NO_IDENTITY": "Cannot send: this session's own", "MCP_NO_ID": "no session id",
                  "MCP_TRACKED_BAD": "Cannot send: %s", "MCP_NOTE": "Message to '%s'", "MCP_QUESTION": "Delivered to '%s' as a question", "MCP_TRACKED": "Delivered to '%s' as a tracked",
                  "MCP_DELEGATE": "Delivered to '%s' as a handoff", "MCP_DELIVERED": "Delivered to '%s'.", "MCP_INBOX_FAULT": "Your inbox cannot be read",
                  "MCP_INBOX_NO_ANSWER": "check_inbox for %s", "MCP_INBOX_UNREACHED": "The mail service could not be reached just now", "MCP_NO_MAIL": "No new messages.",
                  "MCP_WORKING_NEEDS": "set_working needs", "MCP_WORKING_CLEARED": "Cleared your", "MCP_WORKING": "Published", "MCP_RECALL_NEEDS": "Give 'to'",
                  "MCP_RECALL_NOTHING": "Nothing to recall", "MCP_RECALLED": "Recalled %d", "MCP_RECALLED_ROW": "  ✕ to", "MCP_KEPT_ROW": "  ✗ NOT recalled", "MCP_UNKNOWN_TOOL": "Unknown tool"},
    "mcp": {"MCP_NO_METHOD": "method not found", "MCP_ERROR": "mcp error on", "MCP_INTERNAL": "internal error"},
    # the bus's
    "deliver": {"HEADER_BREAKS": "deliver to %s: line", "ALREADY_STANDS": "a message with", "NOT_PUBLISHED": "deliver to %s: %s was not",
                "SENDER_HOLDS": "; the sender holds", "NOT_PLACED": "the message could", "READ_BEFORE_ROW": "deliver to %s: %s was read",
                "STANDS_ROWLESS": "deliver to %s: %s stands"},
    "_refused_notice": {"DASHBOARD_HEARS": "the dashboard hears", "DASHBOARD_MISSED": "the dashboard could", "NOTICE_REFUSED": "refused the notice",
                        "NOTICE_UNANSWERED": "did not answer"},
    "_say_refused_once": {"REFUSED_KEPT": "%s: %s was refused"},
    "_say_unreadable_once": {"FILE_UNREADABLE": "%s: %s is unreadable"},
    "_mail_unreadable": {"INBOX_OF": "inbox %s", "MAIL_ASIDE": "%s could not be read", "WITH_ERRNO": "%s (errno %s)"},
    "_tell_moved_aside": {"MAIL_FOR": "mail for %s: %s", "NOTICE_FAILED": "the notice for %s"},
    "_say_inbox_unreadable_once": {"INBOX_SKIPPED": "%s; skipped until"},
    "restore": {"RESTORE_UNREADABLE": "restore of %s for %s: its", "RESTORE_FAILED": "restore of %s for %s: the"},
    "restore_stranded": {"RESTORE_NEEDS": "id and a list of", "RESTORED_STRANDED": "restore for %s: %d message(s) the",
                         "RESTORE_HELD": "restore for %s: %d message(s) could", "RESTORE_UNNAMED": "%d message(s) could be neither"},
    "resolve_recipient": {"TO_YOURSELF": "'%s' is THIS session's", "HINT_TWO_HERE": "Two sessions on", "AMBIGUOUS": "'%s' is ambiguous:",
                          "TO_UNREADABLE": "isolation: the RECIPIENT '%s' has a", "TO_THREAD": "isolation: the RECIPIENT '%s' is",
                          "TO_ISOLATED": "isolation: the RECIPIENT '%s' has its", "NO_SESSION": "no live romp session", "CANNOT_TELL": "can't tell whether",
                          "LOOKS_LIVE": "'%s' looks live"},
    "_push_disabled": {"SENTINELS_UNREAD": "the push sentinels", "SENTINELS_LAST": "the last known", "SENTINELS_NONE": "no answer known"},
    "_sweep_orphans": {"SWEEP_FAILED": "the orphan sweep could"},
    "_sweep_gone_doubts": {"GIVE_UP_FAILED": "mail in doubt for %s, which"},
    "_sweep_box": {"UNDELIVERED": "↩ UNDELIVERED —", "ORPHAN_SITE": "orphan sweep", "ORPHAN_NOTE": "the bounce note", "ORPHAN_FAILED": "bounce to %s failed:", "NOT_REMOVED": "bounced mail %s for",
                       "ORPHAN_WHY": "recipient exited;"},
    "_tell_cut_and_gone": {"MAY_NOT_HAVE_ARRIVED": "↩ MAY NOT HAVE ARRIVED", "CUT_NOTE": "the note for"},
    "_warn_stuck_mail": {"STUCK_SITE": "stuck-mail warning", "STUCK_NOTE": "the warning for", "STUCK_FAILED": "stuck-warn to %s", "BUS_NAME": "Romp Postal Service"},
    "_stuck_warn_text": {"HELD_UNREADABLE": "↩ HELD — '%s' has", "HELD_THREAD": "↩ HELD — '%s' is", "STILL_UNDELIVERED": "↩ STILL UNDELIVERED"},
    "format_push": {"PUSH_PARKED": " · ⏸ parked (you", "PUSH_HEAD": "## 📬 from %s ·", "PUSH_ID": "<!-- romp-msg-id:", "PUSH_KIND": "<!-- romp-msg-kind:",
                    "PUSH_REPLY_TOOL": "(to reply, only if substantive: the", "PUSH_REPLY": "(to reply, only if substantive: romp"},
    "_bounce_oversize": {"OVERSIZE_WHY": "your message is", "OVERSIZE_FROM": "romp-postal", "OVERSIZE_NOTE": "undeliverable to",
                         "OVERSIZE_NOT_BACK": "push to %s: the oversize message %s could not be put back (cur/ unreadable); its claim is held for",
                         "OVERSIZE_SITE": "oversize bounce", "OVERSIZE_NOTE_FOR": "the note for %s",
                         "OVERSIZE_BOUNCED": "push to %s: message %s is %d bytes, over the %d-byte /deliver limit;",
                         "OVERSIZE_HELD": "push to %s: the oversize message %s could not be put back (cur/ unreadable); its claim is held$",
                         "OVERSIZE_WAITS": "push to %s: message %s is %d bytes, over the %d-byte /deliver limit,"},
    "_doubt_read": {"DOUBT_UNREAD": "mail in doubt for %s: its record", "DOUBT_DAMAGED": "mail in doubt for %s: %d entries"},
    "_doubt_write": {"DOUBT_UNWRITTEN": "mail in doubt for"},
    "_ask_about_doubt": {"DOUBT_ANSWERED": "push to %s: %d", "DOUBT_NOT_TAKEN": "; %d not taken,", "DOUBT_HELD": "; %d held for the", "DOUBT_PASSED": "mail in doubt for %s: %s cannot"},
    "_push": {"NO_KERNEL": "kernel unreachable", "NO_ANSWER": "no answer from", "EARLIER_POST": "an earlier post", "ANSWERED_HTTP": "kernel answered",
              "NOT_INJECTED": "not injected", "DEFERRED": "push to %s deferred", "AFTER_LANDED": " after %d landed", "KEPT_CLAIMED": "; %d kept claimed",
              "NOT_ANSWERED_FOR": "; %d could not", "PUSH_ERROR": "push error for"},
    "_wake_when_ready": {"WAKE_FAILED": "wake wait failed"},
    "_as_bool": {"NOT_A_BOOL": "'%s' must be true"},
    "_body": {"BODY_CHUNKED": "Transfer-Encoding is", "BODY_TWO_LENGTHS": "body could not be read: more", "BODY_BAD_LENGTH": "body could not be read: Content-Length",
              "BODY_TOO_LARGE": "request body of", "BODY_LATE": "body could not be read: %d", "BODY_SHORT": "body could not be read: read",
              "BODY_NOT_OBJECT": "body must be a"},
    "do_GET": {"TOKEN_REQUIRED": "token required", "CANNOT_LIST": "can't tell which", "BAD_ID": "missing or invalid", "NOT_FOUND": "not found"},
    "do_POST": {"BAD_JSON": "bad json", "NO_SENDER": "sender identity", "ALREADY_RELAYED": "already relayed", "NO_FROM_ID": "missing from_id"},
    "_write_port_record": {"PORT_UNRECORDED": "the port record"},
    "_monitor": {"NOBODY_LEFT": "no romp clients"},
    "_restart_self": {"SOURCE_CHANGED": "source changed on disk —"},
    "_hold_claim": {"CLAIM_UNRECORDED": "held claim %s for"},
    "_retry_held": {"CLAIM_BACK": "held claim %s for", "CLAIMS_UNWRITTEN": "held claims marker"},
    "_retry_pending": {"DOUBT_NOT_BACK": "mail in doubt for %s could"},
    "_retry_loop": {"RETRY_FAILED": "the retry pass failed"},
    "_reconcile_markers": {"RECONCILE_FAILED": "marker reconcile"},
    "_rebuild_rows_for_rowless_mail": {"ROWLESS_STAYS": "mail %s for %s stands", "ROWLESS_MENDED": "mail %s for %s stood"},
    "_sweep_unfinished_writes": {"TEMP_UNKNOWN": "unfinished mail %s for %s left", "TEMP_KEPT": "unfinished mail %s for %s could",
                                 "TEMP_OF_PUBLISHED": "unfinished mail %s for %s removed at start;", "TEMP_REMOVED": "unfinished mail %s for %s removed at start%s",
                                 "TEMP_CLOSED": "; its sent row", "START_REMOVED": "%d unfinished mail", "START_STANDING": "%d of them the temp of a message",
                                 "START_RECOVERED": "%d delivered message(s)", "START_NOTICE": "mail service start:"},
    "serve": {"ALREADY_RUNNING": "bus already running", "NOT_SORTED": "the mail the last bus", "BUS_UP": "bus up on %s (pid"},
    "peer_update": {"PEER_NEEDS_TRUST": "host and trust", "PEER_NEEDS_PORT": "host and port required"},
    "self_host": {"HOST_UNSAFE": "self_host: kernel", "HOST_ENV_UNSAFE": "self_host: ROMP_POSTAL_HOST=%r"},
    "readbox_put": {"RECEIPT_UNSAFE": "readbox_put: refusing", "RECEIPT_UNWRITTEN": "readbox_put %s/%s:"},
    "peer_seen_add": {"SEEN_UNWRITTEN": "peer-seen append"},
    "quarantine_decide": {"HOLDS_NOTHING_FOR": "this bus holds", "NOT_HELD": "no held message"},
}


def rust(text):
    out = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t"}
    return '"%s"' % "".join(out.get(c) or (c if c.isprintable() else "\\u{%x}" % ord(c)) for c in text)


def fingerprint(source):
    """The length of these bytes and their FNV-1a hash of 64 bits, as handoff::fingerprint has it."""
    h = 0xCBF29CE484222325
    for b in source:
        h = (h ^ b) * 0x100000001B3 & 0xFFFFFFFFFFFFFFFF
    return "%d %016x" % (len(source), h)


def generate(source):
    tree = ast.parse(source)
    constants, functions = {}, {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            functions[node.name] = node
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id.isupper():
            try:                                             # a literal, or one made of literals and the constants before it
                constants[node.targets[0].id] = eval(compile(ast.Expression(node.value), str(SOURCE), "eval"), {"__builtins__": {}}, constants)
            except Exception:
                pass                                         # made of anything else, and none of these
    lines = ["//! The mail service's texts, copied out of postal/postal_service.py. Written by scripts/mail_texts.py: change them there, then run it.", "",
             "/// The file these are from (handoff::fingerprint): the one whose work this program does.",
             "pub const FINGERPRINT: &str = %s;" % rust(fingerprint(source))]
    for name in CONSTANTS:
        value = constants[name]
        if isinstance(value, str):
            lines.append("pub const %s: &str = %s;" % (name, rust(value)))
        else:
            lines.append("pub const %s: [&str; %d] = [%s];" % (name, len(value), ", ".join(map(rust, value))))
    lines.append("/// The tools as `json.dumps` writes them.")
    lines.append("pub const MCP_TOOLS: &str = %s;" % rust(json.dumps(constants["MCP_TOOLS"])))
    for name, wanted in INLINE.items():
        lines += ["", "// %s" % name]
        texts = {n.value for n in ast.walk(functions[name]) if isinstance(n, ast.Constant) and isinstance(n.value, str)} - {ast.get_docstring(functions[name], clean=False)}
        for const, begins in wanted.items():
            found = sorted(t for t in texts if (t + "$").startswith(begins))
            if len(found) != 1:
                raise SystemExit("%s: %d texts of %s begin with %r" % (const, len(found), name, begins))
            lines.append("pub const %s: &str = %s;" % (const, rust(found[0])))
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    TARGET.write_text(generate(SOURCE.read_bytes()), encoding="utf-8")
    print(TARGET)
    sys.exit(0)
