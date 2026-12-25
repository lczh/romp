#!/usr/bin/env python3
"""The mail matchers over a tool event look for their words before their pattern (kernel._cli_send_match, _reads_mail; 2026-12-25): they answer
as the patterns alone do."""
import collections
import json
import os
import random
import tempfile
import unittest

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
km = load_source("romp_kernel_postal_guard", os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin", "romp-kernel"))
BITS = ("romp", " ", "\t", "\n", "mail", "--mail", "send", "inbox", "recv", "peek", "drain", "api", "hello there", "--kind question", "&&", ";", "|", "grep", "Romp", "-postal-service", "é", '"', "\\", "xromp", "check")


class Guards(unittest.TestCase):
    def test_they_answer_as_the_patterns_do(self):
        r, seen = random.Random(2), collections.Counter()
        for i in range(30000):
            words = r.choice((r.choices(BITS, k=r.randrange(9)), ["romp", " ", r.choice(("mail", "--mail")), " ", r.choice(("send", "inbox", "peek")), " ", "api", " ", "hello"]))
            cmd = r.choice(("", "ls; ", "echo ")) + "".join(words)
            raw = r.choice((json.dumps({"command": cmd, "description": r.choice(BITS)}), cmd, json.dumps({"command": cmd})[:20], "", None))
            ev = {"kind": r.choice(("tool", "tool", "tool", "user")), "name": r.choice(("Bash", "Bash", "Bash", "Read", "check_inbox", "mcp__romp-postal-service__check_inbox", "check_inbox\n", "xcheck_inbox", None)), "input": raw}
            send = km._CLI_SEND_RE.search(raw or ""); got = km._cli_send_match(ev)
            self.assertEqual(got and got.groups(), send and send.groups(), ev)
            want = ev["kind"] == "tool" and (bool(km._INBOX_TOOL_RE.search(ev["name"] or "")) or ev["name"] == "Bash" and bool(km._CLI_MAIL_READ_RE.search(km._bash_command(ev))))
            self.assertEqual(km._reads_mail(ev), want, ev)
            seen["send"] += bool(send); seen["read"] += want; seen["neither"] += not send and not want
        self.assertGreater(min(seen.values()), 1500, seen)


if __name__ == "__main__":
    unittest.main()
