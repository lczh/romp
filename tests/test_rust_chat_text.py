#!/usr/bin/env python3
"""The chat's text helpers in Rust (rust/crates/romp-read/src/chat/text.rs) against the Python they are ported from, over random
texts made of the wrappers, markers and near-misses each one reads. Rust says exactly what Python says, or refuses where may_refuse
says it may. Every case names the branches of the Python it reached, and a branch no case reached fails the run. One process
(`romp-read --fn`) answers them all; skipped where it is not built (scripts/build-rust-ext.sh; ROMP_READ_BIN names another)."""
import collections
import json
import os
import random
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
ROOT = Path(__file__).resolve().parent.parent
km = load_source("romp_kernel", str(ROOT / "bin" / "romp-kernel"))
em = km.em
REAL = Path(os.environ.get("ROMP_READ_BIN") or ROOT / "rust" / "target" / "ext" / "romp-read")
SOURCE = ROOT / "rust" / "crates" / "romp-read" / "src" / "chat" / "text.rs"
EACH = 4000                                          # random cases for each helper

PYTHON = {
    "split_reminders": km._split_reminders, "strip_harness_preamble": em.strip_harness_preamble,
    "parse_teammate_message": em.parse_teammate_message, "split_followup": km._split_followup,
    "strip_fork_opener": km._strip_fork_opener, "injected_source": em.injected_source, "romp_system_gist": km._romp_system_gist,
    "spend_ceiling": lambda t: km._spend_ceiling_parse(t) is not None, "echo_text_key": km.sb.echo_text_key,
    "msg_tag": lambda t: (lambda m: m and m.group(1))(em.MSG_TAG_RE.search(t)),
    "strip_hook_notices": km._strip_hook_notices, "user_images": km._user_images}

SPACE = ["", "", " ", " ", "\n", "\n\n", "\t", "\x1c", "\xa0", " \n ", "\n \t\n", "\r\n", "\u3000", "\x85", "\u2028", "\u200b"]
WORD = ["a", "fix it", "Q7", "é", "ß", "日本", "🎉", "_", "-", "--", ">", "<", "\"", "'", ".", "]", "[", "\u0301", "İ", "ſ", "0", "=", "-->", "<!--"]
SYSTEM, SCHEDULED = "[SYSTEM NOTIFICATION - NOT USER INPUT]", "[SCHEDULED TASK - AUTOMATED FIRING OF A CONFIGURED PROMPT]"


class Texts:
    """Random texts from one seed."""

    def __init__(self, seed):
        self.r = random.Random(seed)
        self.pick = self.r.choice

    def odds(self, p):
        return self.r.random() < p

    def sp(self):
        return self.pick(SPACE)

    def words(self, n=3):
        return "".join(self.pick(WORD) + self.sp() for _ in range(self.r.randrange(n + 1)))

    def off(self, t, p=0.15):
        """Now and then one character off: gone, doubled, or another in its place."""
        if not t or not self.odds(p):
            return t
        i = self.r.randrange(len(t))
        return t[:i] + self.pick(["", t[i] * 2, self.pick(WORD), self.sp(), t[i].swapcase()]) + t[i + 1:]

    def mix(self, parts, n=5):
        """Up to `n` pieces, each of `parts` (texts, or what makes one) or plain words, with white space around the seams."""
        out = [self.sp()]
        for _ in range(self.r.randrange(n + 1)):
            p = self.pick(parts) if self.odds(0.75) else self.words
            out += [self.off(p if isinstance(p, str) else p(), 0.1), self.sp()]
        return "".join(out)

    def marker(self, name, value):
        return self.off("<!--%s%s:%s%s%s-->" % (self.sp(), name, self.sp(), value, self.sp()))

    # ── each helper's arguments ──
    def split_reminders(self):
        tags = ["system-reminder", "task-notification"]
        whole = lambda: "<%s>%s</%s>" % ((t := self.pick(tags)), self.words(), t)
        nested = lambda: "<%s>%s%s</%s>" % ((t := self.pick(tags)), self.words(1), whole(), t)
        seam = lambda: self.pick("aé") + self.sp() + whole() + self.sp() + "b"
        return [self.mix([whole, whole, seam, seam, nested, *("<%s>" % t for t in tags), *("</%s>" % t for t in tags), "<system-reminder x>"])]

    def strip_harness_preamble(self):
        lines = lambda: "".join(self.words(2) + self.pick(["\n", "\n", "\n ", "\n\n", "\n \n", "\n\x1c\n", "\r\n"]) for _ in range(self.r.randrange(5)))
        return [self.mix([SYSTEM, SCHEDULED, lines, lines, lambda: SYSTEM + " This is automated.\n" + lines()])]

    def parse_teammate_message(self):
        tag = self.pick(["teammate-message", "cross-session-message"])
        names = ["teammate_id", "summary", "from", "from-name", "from", "from-name", "color", "data-summary", "x-from", "éfrom", "teammate-id"]
        value = lambda: self.pick(["", "", " ", "bob", " ann ", "é b", "a>b", "x=y"])
        attr = lambda: self.off('%s="%s"' % (self.pick(names), value()))
        attrs = lambda: "".join(self.pick([" ", " ", "\n", "", "\xa0"]) + attr() for _ in range(self.r.randrange(5)))

        def block():
            t = tag if self.odds(0.9) else self.pick(["teammate-message", "cross-session-message"])
            return self.off("<%s%s%s>%s</%s>" % (t, self.pick(["", "", "", "s", "é", "-x"]), attrs(), self.words(), t))
        return [self.mix([block, block, block, "<%s from=\"a\"" % tag, "<%s>" % tag, "</%s>" % tag, "Another Claude session sent a message:"])]

    def split_followup(self):
        goal = lambda: self.marker("romp-goal-id", self.pick(["g1", "s:g76", "é", "", "a-->", "a--", "a b", "a>b", "-"]))
        quote = lambda: "".join(self.sp() + ">" + self.sp() + self.words(1) + "\n" for _ in range(self.r.randrange(4)))
        return [(quote() if self.odds(0.6) else "") + self.mix([goal, goal, "<!-- romp-injected -->", "<!--", "-->", quote, "<!-- a\nb -->"])]

    def strip_fork_opener(self):
        return [self.pick(["", "", "", " ", "x"]) + self.off(km._FORK_FRAME, 0.2) + self.pick(["", "\n\n", self.sp(), self.words()])]

    def injected_source(self):
        origins = ["task-notification"] * 8 + ["peer", "peer", "channel", "channel", "coordinator", "auto-continuation", "observer", "observer-activity",
                                              "human", "", "some-new-kind", None, 0, 3, True, ["peer"], {"a": 1}]
        some = lambda: self.pick(["ann", "ann", "ann", "", "", " ", None, "é", 7, 0, 0.0, [], ["x"], {}, False, True])
        origin = {"kind": self.pick(origins)}
        for k in ("name", "from", "server", "senderTaskId"):
            if self.odds(0.4):
                origin[k] = some()
        if self.odds(0.5):
            origin["subkind"] = self.pick(["scheduled-trigger", "peer-send-message", "other", None, 5])
        if self.odds(0.35):
            origin = self.pick([None, {}, "peer", 5, [], {"name": "x"}])
        quoted = lambda: self.pick(['"a job"', '"a job"', '"é\n🎉"', '""', '"', '" "', "it"])
        said = lambda: self.off(self.pick(["Agent", "Background command", "agent", "SubAgent", "Monitor"]) + self.pick([" ", "\n", "\xa0", "", "  "])
                                + quoted() + self.sp() + self.pick(["came to rest", "completed", "completed (exit code 0)", "failed", "completed\nmore", ""]))
        fields = [lambda: "<summary>%s</summary>" % self.mix([said, said, " completed", " came to rest"], 2),
                  lambda: "<summary>%s</summary>" % said(),
                  lambda: "<status>%s</status>" % self.pick(["completed", "FAILED", " Killed ", "", "STRAßE É", "İX", "ΟΔΟΣ", "\u212a", "\u0264\ua7cb"]),
                  "<task-id>t1</task-id>", "<status>", "</summary>", "<task-id>", "<summary>"]
        reminders = [self.mix(fields, 4) for _ in range(self.r.randrange(4))]
        author = self.pick(["system"] * 4 + [None] * 4 + ["sdk"] * 4 + ["human", "romp", "teammate", "", {"peer": "x"}, {}, 5, ["system"]])
        preamble = self.pick(["", "", self.sp() + self.off(SCHEDULED) + self.words(), SYSTEM + " x", "x " + SCHEDULED])
        return [author, origin, reminders, preamble]

    def romp_system_gist(self):
        gist = lambda: self.marker("romp-gist", self.pick(["", "a head", "é  🎉", "a\nb", "a--> b", "a - b", " x"]))
        return [self.pick([lambda: self.mix([gist, "<!--", "romp-gist:"]), self.guard, self.debt, lambda: self.guard() + gist()])()]

    def guard(self):
        figure = lambda: self.pick(["1,240", "9", "0", "1,,", ",1", "", "١", "12 "])
        return self.sp() + self.off(km.SPEND_CEILING_HEAD % (figure(), figure())) + self.words()

    def debt(self):
        name = lambda: self.pick(["ann", "bob_2", "é🎉", "a.b", "a b", "", "x:"])
        if self.odds(0.2):                           # the message as the kernel writes it
            asks = [(name(), 1, self.pick(["delegate", "question"]), self.words()) for _ in range(self.r.randrange(1, 4))]
            return km._debt_reminder_body(asks)
        lead = lambda: self.off(self.pick([km.DEBT_LEAD_DELEGATE, km.DEBT_LEAD_ASK]) % name() + self.pick([".", ":\n> do it", ":", ":\n>x", ""]), 0.05)
        ask = self.off(self.pick([km.DEBT_ASK_MANY, km.DEBT_ASK_ONE % name()]), 0.1) + self.pick(["", "", "", " ", "\n", "x"])
        leads = [lead() for _ in range(self.r.randrange(4))]
        return self.sp() + self.pick(["\n\n", "\n\n", "\n\n", "\n", "\n\n\n"]).join(leads + [ask] + ["tail"] * self.r.randrange(2)) + self.sp()

    def spend_ceiling(self):
        return [self.guard()]

    def echo_text_key(self):
        return [self.sp() + self.words() + self.sp()]

    def msg_tag(self):
        value = lambda: self.pick(["kickoff", "a", "A-1", "a-", "a--", "a---", "-a", "", "a_b", "é", "x" * 23, "x" * 24, "x" * 25, "y" * 21 + "---", "a b"])
        return [self.mix([lambda: self.marker("romp-tag", value()), "<!-- romp-auto -->"], 3)]

    def strip_hook_notices(self):
        name = lambda: self.pick(["", "", "é", "_", "1", "-", " "]) + self.pick(["PreCompact", "Stop", "ab", "X", "Préc", "Pre1", "PostToolUse"])
        path = lambda: self.pick(["~/.claude/hooks/a.sh", "", " ", "a\nb", "[x", "é", "]"])
        notice = lambda: self.off("%s%s[%s]%scompleted successfully" % (name(), self.pick([" ", "\n", "\xa0", "\x1c ", ""]), path(), self.pick([" ", " \n", ""])))
        return [self.mix([notice, notice, "PreCompact [", "] completed successfully", "Compacted"])]

    def user_images(self):
        ext = lambda: self.pick(["png", "PNG", "jpeg", "jpg", "jpe", "gif", "gİf", "gıF", "webp", "bmp", "svg", "ſvg", "ico", "pngs", "png_", "pngé", "png-2"])
        path = lambda: self.pick(["/", "~/", "", "~", "//"]) + self.pick(["a", "tmp/a", "é/🎉", "", ".", "a.png/b", "a.b"]) + "." + ext()
        near = lambda: self.pick(["", " ", " ", "'", '"', "`", "(", "x", ")", "\x1c"]) + path() + self.pick(["", " ", ",", ")", "'", "."])
        some = lambda: self.pick(["AAAA", "/tmp/a.png", "", None, 0, "é"] * 3 + [5, ["x"]])
        blocks = []
        for _ in range(self.pick([0, 0, 0, 1, 2, 3])):
            source = {k: some() for k in ("data", "path", "media_type") if self.odds(0.6)}
            source["type"] = self.pick(["base64", "base64", "file", None])
            source = source if self.odds(0.9) else self.pick([None, {}, "", "x", 5, [], ["a"]])
            blocks.append(self.pick([{"type": "image", "source": source}] * 6 + [{"type": "text", "text": "/a.png"}, {"type": "image"}, "image", None, 3]))
        return [blocks, near() + self.mix([near, near, near, path], 9), self.odds(0.8)]


def raises(fn, args):
    try:
        return fn(*args), None
    except Exception as e:
        return None, type(e).__name__


def may_refuse(fn, args):
    """What Rust may refuse though Python answers it."""
    if fn == "injected_source":
        return any("Σ" in m for r in args[2] for m in re.findall(r"<status>(.*?)</status>", r, re.S)[:1])
    if fn == "user_images":                          # `%s` of what is no text
        return any(isinstance(b, dict) and isinstance(b.get("source"), dict) and
                   any(b["source"].get(k) and not isinstance(b["source"][k], str) for k in ("data", "media_type")) for b in args[0])
    return False


W = r"<(system-reminder|task-notification)>[^<]*</\1>"
_gist = lambda t: km.ROMP_GIST_RE.search(t)
_lead = lambda t: any(r.match(t.strip()) for r in km._DEBT_LEAD_RES)
_attrs = lambda rx, t: [a for a, _ in rx.findall(t)]
_src = lambda **kw: lambda a, g: isinstance(g, dict) and all(g.get(k) == v for k, v in kw.items())
_from = lambda a: a[1] if isinstance(a[1], dict) else {}
_noted = lambda a, g: isinstance(g, dict) and g["kind"] in ("task", "subagent") and g["status"] != ""

# The branches of each Python helper: a name, and whether a case (its arguments, Python's answer) took it.
BRANCHES = {
    "split_reminders": {
        "no wrapper": lambda a, g: g == (a[0], []) and "<system-reminder>" not in a[0] and "<task-notification>" not in a[0],
        "never closed": lambda a, g: re.search(r"<system-reminder>(?!.*</system-reminder>)", a[0], re.S),
        "both kinds": lambda a, g: len({m.group(1) for m in re.finditer(W, a[0])}) == 2,
        "one inside another": lambda a, g: any("<system-reminder>" in r or "<task-notification>" in r for r in g[1]),
        "a block that says nothing": lambda a, g: re.search(r"<(system-reminder|task-notification)>\s*</\1>", a[0]),
        "a seam with no space": lambda a, g: re.search(r"[^\s>]" + W + r"[^\s<]", a[0]),
        "a seam with a space": lambda a, g: re.search(r"[^\s>][^\S\n]+" + W + r"[^\S\n]*[^\s<]", a[0]),
        "a seam with a line": lambda a, g: re.search(r"[^\s>][^\S\n]*\n[^\S\n]*" + W + r"[^\S\n]*[^\s<]", a[0]),
        "a seam with a paragraph": lambda a, g: re.search(r"[^\s>][^\S\n]*\n[^\S\n]*\n[^\S\n]*" + W + r"\s*[^\s<]", a[0]),
        "a line on each side": lambda a, g: re.search(r"[^\s>][^\S\n]*\n[^\S\n]*" + W + r"[^\S\n]*\n[^\S\n]*[^\s<]", a[0]),
        "nothing left": lambda a, g: not g[0] and g[1]},
    "strip_harness_preamble": {
        "empty": lambda a, g: not a[0],
        "none": lambda a, g: a[0] and not g[1],
        "a system one": lambda a, g: g[1].startswith(SYSTEM), "a scheduled one": lambda a, g: g[1].startswith(SCHEDULED),
        "two sentinels": lambda a, g: a[0].count(SYSTEM) + a[0].count(SCHEDULED) > 1,
        "over several lines": lambda a, g: "\n" in g[1],
        "words before and after": lambda a, g: g[1] and "\n\n" in g[0] and "\n\n" not in a[0],
        "ended by a line of white space": lambda a, g: g[1] and re.search(r"\n[^\S\n]+\n", a[0].partition(g[1])[2][:4]),
        "up to the text's end": lambda a, g: g[1] and a[0].rstrip().endswith(g[1])},
    "parse_teammate_message": {
        "none": lambda a, g: not g and a[0],
        "teammates": lambda a, g: em.TEAMMATE_BLOCK_RE.search(a[0]), "several": lambda a, g: len(g) > 1,
        "cross-session": lambda a, g: g and not em.TEAMMATE_BLOCK_RE.search(a[0]),
        "both, and the first kind stands": lambda a, g: em.TEAMMATE_BLOCK_RE.search(a[0]) and em.CROSS_SESSION_BLOCK_RE.search(a[0]),
        "a longer tag": lambda a, g: re.search(r"<(teammate|cross-session)-message\w", a[0]),
        "never closed": lambda a, g: re.search(r"<teammate-message\b[^>]*>(?!.*</teammate-message>)", a[0], re.S),
        "a name twice": lambda a, g: any(len(re.findall(r'\bsummary="[^"]*"', x)) > 1 for x in _attrs(em.TEAMMATE_BLOCK_RE, a[0])),
        "a name's tail": lambda a, g: any('-summary="' in x for x in _attrs(em.TEAMMATE_BLOCK_RE, a[0])),
        "from-name": lambda a, g: any(re.search(r'(?<![\w-])from-name="[^"]', x) for x in _attrs(em.CROSS_SESSION_BLOCK_RE, a[0])),
        "from, its name empty": lambda a, g: any('from-name=""' in x and re.search(r'(?<![\w-])from="[^"]', x)
                                                for x in _attrs(em.CROSS_SESSION_BLOCK_RE, a[0]))},
    "split_followup": {
        "empty": lambda a, g: not a[0],
        "no marker": lambda a, g: not g[2] and "romp-goal-id" not in a[0], "a near miss": lambda a, g: not g[2] and "romp-goal-id" in a[0],
        "an id up to its -->": lambda a, g: g[2] and re.search(r"goal-id:\s*[^\s>]+-->", a[0]),
        "an id and a space": lambda a, g: g[2] and re.search(r"goal-id:\s*[^\s>]+\s-->", a[0]),
        "no quote": lambda a, g: g[2] and g[0] is None, "a quote": lambda a, g: g[0] and g[3],
        "a quote of several lines": lambda a, g: g[3] and "\n" in g[3],
        "a quote that says nothing": lambda a, g: g[0] == "" and g[3] is None,
        "a first line that says nothing": lambda a, g: g[0] == "" and g[3],
        "a body": lambda a, g: g[2] and g[1] and g[0] is not None, "no body": lambda a, g: g[2] and not g[1],
        "a comment never closed": lambda a, g: g[2] and "<!--" in g[1],
        "a comment over lines": lambda a, g: g[2] and re.search(r"<!--(?:(?!-->).)*\n(?:(?!-->).)*-->", a[0], re.S)},
    "strip_fork_opener": {
        "another opening": lambda a, g: g == a[0] and not a[0].startswith(km._FORK_FRAME),
        "the line alone": lambda a, g: g == a[0] and a[0].startswith(km._FORK_FRAME), "the line gone": lambda a, g: g != a[0]},
    "injected_source": {
        "the person or romp": lambda a, g: a[0] in ("human", "romp"), "a peer's dict": lambda a, g: isinstance(a[0], dict),
        "an origin that is no dict": lambda a, g: isinstance(a[1], (str, int, list)),
        "a peer by kind": lambda a, g: _from(a).get("kind") == "peer" and g and g["kind"] == "peer",
        "a peer by subkind": lambda a, g: _from(a).get("subkind") == "peer-send-message" and g and g["kind"] == "peer",
        "its name": lambda a, g: _src(kind="peer", name="ann")(a, g) and a[1].get("name") == "ann",
        "its address": lambda a, g: _src(kind="peer", name="ann")(a, g) and not a[1].get("name") and a[1].get("from") == "ann",
        "no name": _src(kind="peer", name="another session"), "a subagent's message": _src(kind="peer", subagent=True),
        "an agent": _src(kind="subagent"), "a command": lambda a, g: _src(kind="task", name="a job")(a, g),
        "a cut name": lambda a, g: _noted(a, g) and g["kind"] == "task" and any(re.search(re.escape(g["name"]) + r"\s+(came to rest|completed)", r) for r in a[2]),
        "a completion with a line after": lambda a, g: _noted(a, g) and "\n" in g["name"] and "completed" in g["name"],
        "a task by its id alone": lambda a, g: _src(kind="task", name="task")(a, g) and _noted(a, g),
        "a status of its own": lambda a, g: _src(status="failed")(a, g), "no status": lambda a, g: _noted(a, g) and not any("<status>" in r for r in a[2]),
        "a capital with two code points": lambda a, g: isinstance(g, dict) and "\u0307" in g.get("status", ""),
        "a plain reminder passed over": lambda a, g: _noted(a, g) and len(a[2]) > 1 and "<summary>" not in a[2][0] and "<task-id>" not in a[2][0],
        "reminders not read": lambda a, g: a[0] == "sdk" and any("<task-id>" in r for r in a[2]) and not _noted(a, g),
        "a scheduled trigger": lambda a, g: _src(label="Scheduled task")(a, g) and _from(a).get("subkind"),
        "a task and no word": _src(name="background task", status=""), "a coordinator": _src(name="the coordinating session"),
        "a channel": _src(name="a channel"), "a named channel": lambda a, g: _src(kind="peer")(a, g) and a[1]["kind"] == "channel" and g["name"] == "ann",
        "a continuation": _src(label="Automatic continuation"), "an observer": _src(label="Observer report"),
        "a kind it does not know": _src(label="some new kind"), "a system one": _src(label="System reminder"),
        "a preamble's own word": lambda a, g: _src(label="Scheduled task")(a, g) and not _from(a).get("kind"),
        "nobody": lambda a, g: g is None and a[0] == "sdk"},
    "romp_system_gist": {
        "a marker": lambda a, g: _gist(a[0]) and g, "an empty one": lambda a, g: g == "",
        "a marker over two lines": lambda a, g: re.search(r"romp-gist:[^>]*a\nb", a[0]) and not _gist(a[0]),
        "a marker before the guard's": lambda a, g: _gist(a[0]) and km._spend_ceiling_parse(a[0]),
        "the guard's": lambda a, g: g and g.startswith("Spend guard"), "one waiting": lambda a, g: g and g.startswith("Reminded") and " and " not in g,
        "two waiting": lambda a, g: g and g.startswith("Reminded") and " and " in g and ", " not in g,
        "three waiting": lambda a, g: g and g.startswith("Reminded") and ", " in g,
        "handed work": lambda a, g: g and g.startswith("Reminded") and km._DEBT_LEAD_RES[0].match(a[0].strip()),
        "asked": lambda a, g: g and g.startswith("Reminded") and km._DEBT_LEAD_RES[1].match(a[0].strip()),
        "a lead and no request": lambda a, g: g is None and _lead(a[0]),
        "a request and no lead": lambda a, g: g is None and a[0].strip().startswith("Reply to"), "none": lambda a, g: g is None},
    "spend_ceiling": {"the guard's": lambda a, g: g, "a near miss": lambda a, g: not g,
                      "past white space": lambda a, g: g and a[0][0].isspace(), "a digit of another script": lambda a, g: "$١" in a[0]},
    "echo_text_key": {"empty": lambda a, g: not g, "stripped": lambda a, g: g != a[0], "as it is": lambda a, g: g and g == a[0],
                      "a separator gone": lambda a, g: a[0].startswith("\x1c") and g},
    "msg_tag": {
        "none": lambda a, g: g is None and "romp-tag" not in a[0], "a near miss": lambda a, g: g is None and "romp-tag" in a[0],
        "a tag": lambda a, g: g, "dashes given back": lambda a, g: g and g + "--->" in a[0] or g and g.endswith("-") and g + "-->" in a[0],
        "the longest one": lambda a, g: g and len(g) == 24, "one too long": lambda a, g: g is None and "x" * 25 in a[0]},
    "strip_hook_notices": {
        "none": lambda a, g: not km._HOOK_NOTICE_RE.search(a[0]), "one": lambda a, g: len(km._HOOK_NOTICE_RE.findall(a[0])) == 1,
        "several": lambda a, g: len(km._HOOK_NOTICE_RE.findall(a[0])) > 1, "nothing left": lambda a, g: a[0] and not g,
        "a letter of another script before": lambda a, g: re.search(r"é(PreCompact|Stop|ab|PostToolUse)\s+\[[^\]]+\]\s+completed successfully", a[0]),
        "a near miss": lambda a, g: "completed successfully" in g, "a path over lines": lambda a, g: any("\n" in m for m in km._HOOK_NOTICE_RE.findall(a[0]))},
    "user_images": {
        "inline": lambda a, g: any(i["src"].startswith("data:") for i in g), "inline with no type": lambda a, g: any("image/png;" in i["src"] for i in g),
        "a source path": lambda a, g: a[0] and any(b.get("source", {}) and b["source"].get("path") in [i.get("path") for i in g] for b in a[0]
                                                  if isinstance(b, dict) and isinstance(b.get("source"), dict)),
        "inline, so no scan": lambda a, g: g and "path" not in g[0] and a[2] and km._PREVIEW_IMG_RE.search(a[1]),
        "not the person's": lambda a, g: not a[2] and not g and km._PREVIEW_IMG_RE.search(a[1]),
        "a path at the start": lambda a, g: a[2] and g and a[1].startswith(g[0].get("path", "\0")),
        "the same path again": lambda a, g: a[2] and 0 < len(g) < 4 and "path" in g[0] and len(km._PREVIEW_IMG_RE.findall(a[1])) > len(g) and not a[0],
        "more than four": lambda a, g: len(g) == 4 and len(set(km._PREVIEW_IMG_RE.findall(a[1]))) > 4,
        "a home path": lambda a, g: any(i.get("path", "").startswith("~/") for i in g),
        "a letter re.I takes": lambda a, g: any(i.get("path", "")[-3:] in ("ſvg", "gİf", "gıF") for i in g),
        "cut at an earlier ending": lambda a, g: any(re.search(re.escape(i["path"]) + r"[/.\-]", a[1]) for i in g if "path" in i and not a[0]),
        "none": lambda a, g: a[2] and not a[0] and not g}}


@unittest.skipUnless(REAL.exists(), "romp-read is not built (scripts/build-rust-ext.sh)")
class Same(unittest.TestCase):
    maxDiff = None

    def rust(self, cases):
        lines = "".join(json.dumps({"fn": fn, "args": args}) + "\n" for fn, args in cases)
        p = subprocess.run([str(REAL), "--fn"], input=lines, capture_output=True, text=True, encoding="utf-8", timeout=120)
        out = p.stdout.split("\n")[:-1]
        self.assertEqual((p.returncode, len(out)), (0, len(cases)), p.stderr[-400:])
        return [json.loads(x) for x in out]

    def compare(self, cases):
        """The cases that differ, each with both answers; the refusals by their reason; and Python's answers."""
        wrong, refused, said = [], collections.Counter(), []
        for (fn, args), got in zip(cases, self.rust(cases)):
            want, err = raises(PYTHON[fn], json.loads(json.dumps(args)))
            said.append((want, err))
            if "refused" in got:
                refused[fn, got["refused"]] += 1
                if not err and not may_refuse(fn, args):
                    wrong.append((fn, args, want, got))
            elif err or json.dumps(got["ok"]) != json.dumps(want):
                wrong.append((fn, args, err or want, got))
        return wrong, refused, said

    def test_random_texts(self):
        self.assertEqual(set(BRANCHES), set(PYTHON))
        cases = [(fn, args) for i, fn in enumerate(PYTHON) for t in [Texts(20261224 + i)] for args in (getattr(t, fn)() for _ in range(EACH))]
        cases += [(fn, [""]) for fn in PYTHON if fn not in ("injected_source", "user_images")]
        wrong, refused, said = self.compare(cases)
        self.assertEqual(wrong[:3], [], "%d of %d differ: %s" % (len(wrong), len(cases), collections.Counter(w[0] for w in wrong)))
        # every branch was taken, and each refusal is one of the four there are
        took = collections.Counter((fn, name) for (fn, args), (want, err) in zip(cases, said) if not err
                                   for name, of in BRANCHES[fn].items() if of(args, want))
        self.assertEqual([(fn, n) for fn, of in BRANCHES.items() for n in of if took[fn, n] < 3], [], "branches hardly taken")
        self.assertEqual({k[1] for k in refused}, {"a status with a capital sigma", "an origin's kind that is no text",
                                                   "an image's source that is no dict", "an image's source that is no text"})
        for fn, most in (("injected_source", 0.10), ("user_images", 0.15)):
            self.assertLess(sum(n for (f, _), n in refused.items() if f == fn), most * EACH, "mostly answered")

    def test_every_code_point_at_the_edges(self):
        """A status's small letters, the outer white space, and what bounds a word, over all of Unicode but the surrogates."""
        chars = [chr(c) for c in range(0x110000) if not 0xD800 <= c < 0xE000 and c != 0x3A3]
        cases = [("injected_source", [None, None, ["<task-id><status>|%s|</status>" % "".join(chars[i:i + 512])], ""]) for i in range(0, len(chars), 512)]
        near = [c for c in chars if ord(c) < 0x3100 or ord(c) in (0xFEFF, 0x1F389, 0x1D7CE, 0x20000)]
        cases += [("echo_text_key", [c + "x" + c]) for c in near]
        cases += [("strip_hook_notices", [c + "Stop" + c + "[a]" + c + "completed successfully"]) for c in near]
        cases += [("strip_hook_notices", [c + "Stop [a] completed successfully" + c]) for c in near]
        cases += [("user_images", [[], c + "/a.png" + c + "/b.svg", True]) for c in near]
        cases += [("user_images", [[], "/a.%sif /a.g%sf /a.%svg /a.web%s" % (c, c, c, c), True]) for c in near]
        wrong, refused, _ = self.compare(cases)
        self.assertEqual((wrong[:3], len(wrong), dict(refused)), ([], 0, {}))

    def test_the_messages_the_kernel_writes(self):
        asks = [("ann", 1, "delegate", "do it"), ("bob", 2, "question", ""), ("cy", 3, "question", "why?")]
        texts = [km._spend_ceiling_body(1240, 1000), *(km._debt_reminder_body(asks[:n]) for n in (1, 2, 3))]
        got = [r["ok"] for r in self.rust([("romp_system_gist", [t]) for t in texts])]
        self.assertEqual(got, [km._romp_system_gist(t) for t in texts])
        self.assertEqual(got[0::3], ["Spend guard told it to stop: about $1,240 an hour, over the $1,000 an hour ceiling",
                                     "Reminded it to reply to ann, bob and cy"])
        self.assertEqual(self.rust([("strip_fork_opener", [km._FORK_FRAME + "\n\nhi"])]), [{"ok": "hi"}])


class Wordings(unittest.TestCase):
    def test_the_copied_constants_are_pythons(self):
        src = SOURCE.read_text(encoding="utf-8")
        for name, want in (("FORK_FRAME", km._FORK_FRAME), ("SPEND_CEILING_HEAD", km.SPEND_CEILING_HEAD), ("DEBT_ASK_MANY", km.DEBT_ASK_MANY),
                           ("DEBT_LEAD_DELEGATE", km.DEBT_LEAD_DELEGATE), ("DEBT_LEAD_ASK", km.DEBT_LEAD_ASK), ("DEBT_ASK_ONE", km.DEBT_ASK_ONE)):
            got = re.search(r'^const %s: &str = "((?:[^"\\]|\\\n)*)";$' % name, src, re.M)
            self.assertIsNotNone(got, name)
            self.assertEqual(re.sub(r"\\\n\s*", "", got.group(1)), want, name)
        exts = json.loads(re.search(r"^const PREVIEW_EXTS: \[&str; \d+\] = (\[.*\]);$", src, re.M).group(1))
        self.assertEqual(exts, [k[1:] for k in sorted(km._IMG_MIME)])


if __name__ == "__main__":
    unittest.main()
