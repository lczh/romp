#!/usr/bin/env python3
"""The mail bus against itself: the harness that will hold the Rust `serve` to postal/postal_service.py, proven first.

tests/romp_mail_bus_harness.py plays seeded scenarios to two buses at once and compares all they do; its docstring says how
a bus is driven and what the comparison cannot see. Here, by default, a short run of Python against Python (no difference is
the only right answer) and a few of its planted mistakes (each must be found). More of it by hand:

    ROMP_BUS_FULL=1 python3 -m pytest tests/test_romp_mail_bus.py       # 330 scenarios, every planted mistake
    ROMP_BUS_SECOND=rust/target/ext/romp-mail python3 -m pytest tests/test_romp_mail_bus.py     # another program as the second

With ROMP_BUS_SECOND set the planted mistakes are left out: they are planted in the Python bus.
"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import romp_load  # noqa: E402,F401  the suite's temp root and state floor, also for a direct run of this file
import romp_mail_bus_harness as h  # noqa: E402

FULL = os.environ.get("ROMP_BUS_FULL") == "1"
SECOND = h.second_command()
# one scenario of each family
SHORT = [h.FAMILIES.index(f) for f in dict.fromkeys(h.FAMILIES)]
# planted mistake -> a scenario that is known to meet it, tried first
MET_BY = {
    "a-fault-with-its-path-is-new-each-time": 129, "a-session-once-missed-is-gone": 37, "ambiguous-name-guessed": 95, "bounced-mail-asked-about": 5,
    "claim-lost-at-start": 9, "claim-not-recorded": 0, "cut-claims-left": 5, "cut-row-swallows-the-next": 45, "damage-unsaid": 59,
    "doubled-after-late-answer": 3, "doubt-given-up-by-the-records-age": 37, "doubt-of-the-gone-kept": 37, "header-dropped": 4, "id-repeated": 0,
    "kernel-told-the-bus-holds-it": 120, "loop-guard-off-by-one": 28, "lost-unexec-row": 0, "mail-in-doubt-noted-as-well": 120,
    "mail-in-hand-asked-about": 72, "marker-not-cleared": 0, "newlines-kept": 0, "note-rewritten-in-place": 125,
    "nothing-claimed-counts-as-a-turn": 137, "nothing-claimed-reads-as-no-mail": 10, "old-clock-beside-the-unreadable": 137,
    "one-fault-ends-the-sweep": 129, "one-message-stops-the-claim": 10, "one-sender-ends-the-session": 129, "orphan-grace-inclusive": 34,
    "oversize-note-missing": 63, "park-flag-lost": 9, "patience-a-second-short": 20, "patience-by-the-time-of-day": 20, "recall-left-open": 107,
    "receipt-missing": 12, "refusal-text": 31, "refusals-never-over": 20, "refused-banner-not-first": 75, "retry-never-ends": 3,
    "room-again-and-nothing-written": 133, "row-before-publish": 10, "row-keys-reordered": 0, "shorter-deliver-limit": 1, "stuck-mail-settled": 120,
    "temp-left-behind": 0, "token-not-checked": 4, "told-again-at-every-sweep": 142, "torn-flags-open": 50, "unread-mail-destroyed-untold": 142,
    "unreadable-mail-in-the-way": 129, "unwritten-record-forgotten": 120, "unwritten-row-accepted": 2, "warned-twice": 3, "wrong-box": 3,
    "wrong-status": 92}
QUICK = ["doubled-after-late-answer", "claim-lost-at-start", "row-before-publish", "retry-never-ends", "wrong-box", "id-repeated", "mail-in-hand-asked-about",
         "patience-by-the-time-of-day", "cut-row-swallows-the-next", "stuck-mail-settled", "note-rewritten-in-place",
         "one-message-stops-the-claim", "room-again-and-nothing-written", "unread-mail-destroyed-untold", "one-sender-ends-the-session"]


def tearDownModule():
    h.close_kit()


class TwoBuses(unittest.TestCase):
    def test_the_two_buses_do_the_same(self):
        many = range(330) if FULL else SHORT
        done = list(h.run_many(many, jobs=2 if FULL else 1, second=SECOND))
        wrong = [r for r in done if r[2]]
        self.assertEqual([], [r[:2] for r in wrong], "\n\n".join(r[2] for r in wrong[:3]))
        if SECOND:                                  # a second program that ran the Python one was compared with itself
            ran = [p for r in done for p in r[5]]
            self.assertLess(ran.count("python"), len(ran) / 2, "the second program mostly handed itself to Python")


@unittest.skipIf(SECOND, "the mistakes are planted in the Python bus")
class PlantedMistakes(unittest.TestCase):
    """The comparison is worth what it can find: a bus with one mistake in it must differ."""

    def found(self, name):
        tries = [MET_BY[name]] + (list(range(330)) if FULL else [])
        return next((r for r in h.run_many(tries, jobs=1, stop_at_first=True, mutant_=name) if r[2]), None)

    def test_each_is_found(self):
        self.assertEqual(sorted(MET_BY), sorted(h.MUTANTS))
        for name in sorted(h.MUTANTS) if FULL else QUICK:
            with self.subTest(name):
                got = self.found(name)
                self.assertIsNotNone(got, "%s went unseen" % name)
                self.assertFalse(got[2].startswith("HARNESS"), got[2])


class Names(unittest.TestCase):
    """Ids are compared by name, and the naming must not hide a wrong or a repeated one."""

    def setUp(self):
        self.dir = h.tempfile.mkdtemp()
        self.w = h.World("a", self.dir, ["true"])
        self.addCleanup(self.w.close)
        self.w.pids = {"77": "p0"}

    def row(self, raw, body):
        return json.dumps({"t": 5, "ev": "sent", "id": raw, "body": body})

    def id(self, n, second=1700000000, pid=77):
        return "%d.%d_%032x.%s" % (second, pid, n, h.HOST_NAME)

    def test_two_worlds_give_one_message_one_name_whatever_the_order(self):
        other = h.World("b", self.dir, ["true"])
        self.addCleanup(other.close)
        self.w.learn([self.row(self.id(9), "one"), self.row(self.id(1), "two")], {})
        other.learn([self.row(self.id(4), "two"), self.row(self.id(5), "one")], {})
        self.assertEqual(self.w.map(self.id(9)), other.map(self.id(5)))
        self.assertEqual(self.w.map(self.id(1)), other.map(self.id(4)))

    def test_an_id_used_again_keeps_its_first_name(self):
        self.w.learn([self.row(self.id(1), "one")], {})
        self.w.learn([self.row(self.id(1), "two"), self.row(self.id(2), "three")], {})
        self.assertEqual([self.w.map(self.id(n)) for n in (1, 1, 2)], ["<id1>", "<id1>", "<id2>"])

    def test_a_wrong_second_process_or_random_part_is_told(self):
        self.w.learn([self.row(self.id(1), "one"), self.row(self.id(2, pid=78), "two"), self.row(self.id(1, second=1700000009), "x")], {})
        told = "\n".join(sorted(self.w.facts))
        self.assertIn("made at 1700000000 by p0", told)
        self.assertIn("by 78", told)
        self.assertIn("ITS RANDOM PART IS NOT NEW", told)

    def test_an_id_of_another_form_stays_as_it_is(self):
        short = self.id(1).replace("0" * 9, "0" * 8, 1)
        self.assertEqual(self.w.map(short), short)

    def test_messages_of_one_second_are_put_in_one_order_and_others_are_not(self):
        reply = "HTTP/1.0 200 OK\r\nServer: x\r\n\r\n%s"
        a, b, late = self.id(9), self.id(3), self.id(1, second=1700000001)
        self.w.learn([self.row(a, "one"), self.row(b, "two"), self.row(late, "late")], {})
        right = h.view_reply(self.w, reply % json.dumps({"messages": [{"id": b}, {"id": a}, {"id": late}]}))
        self.assertEqual([m["id"] for m in json.loads(right[-1])["messages"]], [self.w.map(a), self.w.map(b), self.w.map(late)])
        self.assertNotIn("MESSAGES OUT OF ORDER", right)
        self.assertIn("MESSAGES OUT OF ORDER", h.view_reply(self.w, reply % json.dumps({"messages": [{"id": late}, {"id": a}]})))

    def test_bytes_a_parsed_body_would_hide_are_told(self):
        self.assertIn("NOT AS PYTHON WRITES IT", "".join(h.view_reply(self.w, 'HTTP/1.0 200 OK\r\n\r\n{"ok":true}')))

    def test_the_machines_own_ports_are_never_chosen(self):
        every = {port for pid in range(100) for port in h.port_slice(pid)}
        self.assertFalse(every & set(h.REAL_PORTS))
        self.assertLess(max(every), 32768)

    def test_a_port_of_one_run_is_not_given_to_another(self):
        port, held = h.free_port()
        h._PORTS.insert(0, port)                    # what a second run would try
        other, held_too = h.free_port()
        held.close(), held_too.close()
        self.assertNotEqual(port, other)


if __name__ == "__main__":
    unittest.main()
