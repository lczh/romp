#!/usr/bin/env python3
"""The chat's tool rows in Rust (rust/crates/romp-read/src/chat/tools.rs) against kernel.py's own functions, over random inputs, where
the program is built (tools/build-rust-ext.sh). Rust gives Python's exact answer or refuses: a refusal is right where Python raises,
and allowed where the module says a case is not ported (`Case.excuse`), nowhere else. Every line of the Python must have run."""
import ast
import collections
import inspect
import json
import linecache
import os
import random
import re
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
ROOT = Path(__file__).resolve().parent.parent
km = load_source("romp_kernel_chat_tools", str(ROOT / "bin" / "romp-kernel"))
REAL = ROOT / "rust" / "target" / "ext" / "romp-read"
SOURCE = ROOT / "rust" / "crates" / "romp-read" / "src" / "chat" / "tools.rs"
N = int(os.environ.get("ROMP_CHAT_TOOLS_CASES", "3000"))   # of each helper

SPACES = ["", " ", "\n", "\t ", "\x1c", "\x85", "\u2003", "\u200b"]
BREAKS = ["\n", "\r", "\r\n", "\n\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\u2028", "\u2029", "\n\n"]
WORDS = ["a", "Boston, MA", "é", "日本", "👩‍💻", "\U0001f600", 'say "hi"', "“x”", "\x00", "\\", "x=y", "ß", "end\n", ",", "0", "None"]
SCALARS = [None, True, False, 0, 1, -7, 0.0, -0.0, 1.5, 1e16, 1e-07, 5e-324, 2**63 - 1, 2**70, -2**80, "", "x", float("nan"), float("inf"), float("-inf")]
STAMPS = ["2026-12-24T10:00:%02d.%03dZ" % (n, n * 7) for n in range(12)]


class Kernel:
    """The kernel's functions, by name, over its globals with some of them replaced: `str` and `int` watched, so that a test knows
    when Python wrote the str() of a list or a dict, or read a number Rust does not hold."""

    def __init__(self):
        self.flag, watch = None, self

        def py_str(v=""):
            if isinstance(v, (list, dict)):
                watch.flag = "str of a container"
            return str(v)

        def py_int(v):
            if isinstance(v, str) and not v.isascii():
                watch.flag = "digits"
            n = int(v)
            if abs(n) > 2**63 - 2**12:
                watch.flag = "past i64"
            return n
        self.ns = {**vars(km), "str": py_str, "int": py_int}
        self.codes = {}
        for name in ("_edit_diff", "_ask_fill_answers", "_ask_fill_chosen"):
            self.lift(name, self.ns)
        self.lift("_patch_rows", {**vars(km), "int": py_int})
        for name in ("iso", "_thought_tokens", "_interrupt_settle", "_stamp_interrupt_causes", "_spend_cut_runs", "_drop_cut_settles",
                     "_ev_epoch", "_stamp_running_tools", "_uniq_event_uuids"):
            self.lift(name, vars(km))
        # the tool_use branch of build_session's loop, as it stands, but for the skip that stays in the loop
        tree = ast.parse(textwrap.dedent(inspect.getsource(km.build_session)))
        [branch] = [n for n in ast.walk(tree) if isinstance(n, ast.If) and ast.unparse(n.test) == "b.get('type') == 'tool_use'"]
        skip, *body = branch.body
        assert ast.unparse(skip) == "if b.get('name') in ('TaskCreate', 'TaskUpdate'):\n    continue", ast.unparse(skip)
        fn = ast.parse("def tool_row(b, a, ts):\n    by_tool, events = {}, []\n    return events[0]")
        fn.body[0].body[1:1] = body
        exec(compile(ast.fix_missing_locations(fn), "tool_use", "exec"), self.ns)
        self.codes["tool_row"] = self.ns["tool_row"].__code__

    def lift(self, name, ns):
        f = getattr(km, name)
        g = types.FunctionType(f.__code__, ns, name, f.__defaults__, f.__closure__)
        if ns is self.ns:
            ns[name] = g
        setattr(self, name, g)
        self.codes[name] = f.__code__


K = Kernel() if REAL.exists() else None


class Lines:
    """The lines of some functions that ran."""

    def __init__(self, names):
        self.want = {K.codes[n]: n for n in names}
        self.ran = collections.defaultdict(set)

    def __enter__(self):
        def local(frame, event, _arg):
            if event == "line":
                self.ran[frame.f_code].add(frame.f_lineno)
            return local
        self.was = sys.gettrace()
        sys.settrace(lambda frame, _event, _arg: local if frame.f_code in self.want else None)
        return self

    def __exit__(self, *_):
        sys.settrace(self.was)

    def missed(self):
        out = []
        for code, name in self.want.items():
            lines = {ln for _, _, ln in code.co_lines() if ln and ln != code.co_firstlineno}
            out += ["%s:%d: %s" % (name, ln, linecache.getline(code.co_filename, ln).strip()) for ln in sorted(lines - self.ran[code])]
        return out


def ask(lines):
    p = subprocess.run([str(REAL), "--fn"], input="".join(x + "\n" for x in lines).encode(), capture_output=True, timeout=120)
    got = p.stdout.decode().splitlines()
    assert len(got) == len(lines), "the program ended at line %d of %d: %s" % (len(got), len(lines), p.stderr.decode()[-500:])
    return got


class R(random.Random):
    """Random pieces of transcripts."""

    def few(self, most, make):
        return [make() for _ in range(self.randrange(most + 1))]

    def p(self, chance):
        return self.random() < chance

    def words(self, most=5):
        return "".join(self.choice(self.choice((WORDS, WORDS, SPACES, BREAKS))) for _ in range(self.randrange(most + 1)))

    def scalar(self):
        return self.choice(SCALARS)

    def odd(self):
        """What a text's place can hold in a record no one checked."""
        return self.choice((self.scalar, self.scalar, self.words, lambda: self.choice(([], {}, ["x"], {"a": None}, [[]]))))()

    def texty(self, odd=0.15):
        return self.odd() if self.p(odd) else self.words()

    def some(self, **make):
        """A dict of these, each missing now and then, in any order."""
        keys = [k for k in make if self.p(0.85)]
        self.shuffle(keys)
        return {k: make[k]() for k in keys}


class Case(unittest.TestCase):
    seed = 20261224

    def run_all(self, fn, cases, python, names, meet, least, excuse=lambda _args: None, never=()):
        """`python(*args)` against Rust's `fn(*args)` as JSON text. `meet(answer, *args)` counts in self.met what a case showed, and
        `least` is what must have been; `never`: the lines of the Python that no JSON reaches."""
        self.met = collections.Counter()
        lines = [json.dumps({"fn": fn, "args": c}) for c in cases]
        want, refusable = [], []
        with Lines(names) as ran:
            for line in lines:
                args = json.loads(line)["args"]
                why = excuse(args)
                K.flag = None
                try:
                    got = python(*args)
                except Exception as e:
                    want.append(None)
                    refusable.append(type(e).__name__)
                    continue
                want.append(json.dumps({"ok": got}))
                refusable.append(why or K.flag)
                meet(got, *args)
        n = collections.Counter()
        for line, w, why, g in zip(lines, want, refusable, ask(lines)):
            if g.startswith('{"refused": '):
                self.assertTrue(why, "%s refused what Python answers: %s\n%s\nPython: %s" % (fn, g[:300], line[:1500], (w or "")[:1500]))
                n["refused, Python raises" if w is None else "refused, not ported"] += 1
            else:
                self.assertEqual(g if len(g) < 5000 else g == w or g[:5000], w if len(g) < 5000 else True, "%s: %s" % (fn, line[:1500]))
                n["same"] += 1
        self.assertEqual([x for x in ran.missed() if x.split(": ", 1)[1] not in never], [], "lines of the Python no case reached")
        self.assertEqual({k: self.met[k] for k in least if self.met[k] < 5}, {}, dict(self.met))
        self.assertGreater(n["same"], len(cases) / 2, dict(n))
        if os.environ.get("ROMP_CHAT_TOOLS_SAY"):
            print("\n%s: %d cases, %s, met %s" % (fn, len(cases), dict(n), dict(self.met)), file=sys.stderr)
        return n


@unittest.skipUnless(REAL.exists(), "romp-read is not built")
class Tools(Case):
    def test_the_copied_constants(self):
        src = SOURCE.read_text()
        kinds = re.search(r"const OVERLAY_KINDS: \[&str; \d+\] = \[(.*?)\];", src, re.S).group(1)
        self.assertEqual(sorted(json.loads("[%s]" % kinds)), sorted(km._OVERLAY_KINDS))
        for name in ("INTR_RESTART_SIG", "INTR_CRASH_SIG"):
            self.assertEqual(json.loads(re.search(r"const %s: &str = (\".*?\");" % name, src).group(1)), getattr(km, name))
        self.assertEqual(km._SEND_TOOL_RE.pattern, r"(?:^|__)send_message$")

    def test_iso(self):
        r = R(self.seed)
        ends = [-62135596800, 253402300799, 0, 951782400, 4107542400]   # datetime's first and last second, and days about a leap day
        cases = [[t + d] for t in ends for d in (-86400, -1, 0, 1, 86400, -0.4, 0.4, 0.9999995, 0.99999951, -5e-7, -4e-7, 0.5)]
        cases += [[x] for x in (float("nan"), float("inf"), float("-inf"), -0.0, 1e300, 1e15, -1e18, 2**62, 1.9999995, 2.9999995, -1.0000005)]
        for _ in range(N):
            t = r.choice((r.randint(-62135596800, 253402300799), r.randint(0, 2 * 10**9), r.randint(-10**12, 10**12)))
            cases.append([r.choice((t, float(t), t + r.random(), r.randrange(10**9) + r.randrange(2 * 10**6 + 1) / 2e6))])

        def meet(got, t):
            self.met["none" if not got else "float" if isinstance(t, float) else "int"] += 1
        self.run_all("iso", cases, K.iso, ["iso"], meet, ("none", "float", "int"))

    def input(self, r, name):
        def edit():
            return r.odd() if r.p(0.03) else r.some(old_string=lambda: r.texty(0.1), new_string=lambda: r.texty(0.1))

        def option():
            return r.odd() if r.p(0.02) else r.some(label=lambda: r.texty(0.06), description=lambda: r.texty(0.06), preview=r.words)

        def question():
            return r.odd() if r.p(0.02) else r.some(question=lambda: r.texty(0.06), header=lambda: r.texty(0.1), multiSelect=r.scalar,
                                                    options=lambda: r.odd() if r.p(0.04) else r.few(4, option))
        inp = r.some(description=lambda: r.words(400) if r.p(0.1) else r.texty(0.15), command=r.words, file_path=lambda: r.texty(0.3),
                     path=lambda: r.texty(0.3), number=r.scalar, nested=lambda: {"é": [r.scalar(), {"b": r.words()}]})
        if name in ("Edit", "MultiEdit", "Write") or r.p(0.1):
            inp.update(r.some(old_string=lambda: r.texty(0.1), new_string=lambda: r.texty(0.1)) if r.p(0.6) else {})
            if r.p(0.5):
                inp["edits"] = r.odd() if r.p(0.1) else r.few(4, edit)
        if name == "AskUserQuestion" or r.p(0.05):
            inp["questions"] = r.odd() if r.p(0.05) else r.few(3, question)
        if r.p(0.1):
            inp["body"] = r.choice(WORDS) * r.randrange(1500, 4500)
        return inp

    def test_tool_row(self):
        r = R(self.seed)
        names = ["Edit", "MultiEdit", "Write", "Edit", "AskUserQuestion", "AskUserQuestion", "Bash", "send_message", "mcp__post__send_message", "_send_message",
                 "send_message\n", "x__send_message\n\n", "resend_message", "send_message2", "", None, 0, "日本", "send_message\r"]
        cases = []
        for i in range(2 * N):
            name = r.odd() if r.p(0.02) else r.choice(names)
            b = r.some(id=lambda: r.odd() if r.p(0.05) else "toolu_%d" % i, name=lambda: name, type=lambda: "tool_use")
            if r.p(0.95):
                b["input"] = r.odd() if r.p(0.04) else self.input(r, name)
            cases.append([b, r.choice(("u-1", None, 5)), r.choice((None, "", STAMPS[1]))])
        # one of 100 KB in each place that is kept whole or cut
        long = "é\r\n👩‍💻 \x85x" * 12000
        for name, inp in (("Edit", {"old_string": long, "new_string": long, "file_path": "/a"}), ("Bash", {"command": long, "description": long}),
                          ("mcp__post__send_message", {"body": long}), ("AskUserQuestion", {"questions": [{"question": long, "options": [{"label": long}]}]})):
            cases.append([{"type": "tool_use", "id": "t", "name": name, "input": inp}, "u", STAMPS[0]])

        def meet(ev, b, _uuid, _ts):
            inp = b.get("input") if isinstance(b.get("input"), dict) else {}
            for k, on in (("not an object", bool(b.get("input")) and not inp), ("a list that is none", any(inp.get(k) and not isinstance(inp[k], list) for k in ("edits", "questions"))), ("diff", ev["diff"]), ("null written None", "- None" in ev["diff"].split("\n")), ("edits", "edits" in inp and ev["diff"]),
                          ("cut", len(ev["input"]) == 4000), ("whole", len(ev["input"]) > 4000), ("desc cut", len(ev["desc"]) == 200),
                          ("no name", "name" not in b), ("null name", "name" in b and b["name"] is None), ("no input", ev["input"] == "{}"),
                          ("a number's file", isinstance(ev["file"], (int, float))), ("path", ev["file"] and not inp.get("file_path")),
                          ("ask", ev.get("askAnswer")), ("no questions", ev.get("askAnswer") == []),
                          ("options", any(q["options"] for q in ev.get("askAnswer") or ())), ("no header", any(q["header"] is None for q in ev.get("askAnswer") or ()))):
                self.met[k] += bool(on)
        self.run_all("tool_row", cases, lambda b, uuid, ts: K.ns["tool_row"](b, {"uuid": uuid}, ts), ["tool_row", "_edit_diff"], meet, (
            "not an object", "a list that is none", "diff", "null written None", "edits", "cut", "whole", "desc cut", "no name", "null name", "no input", "a number's file", "path", "ask", "no questions",
            "options", "no header"))

    def test_patch_rows(self):
        r = R(self.seed)
        numbers = ["12", " 7\n", "+3", "-4", "1_0", "1__0", "_1", "1_", "", "+", "- 1", "0x1", "007", "\x1c5", "\x855\u2003", "５", "é", "9" * 19, "9" * 30, "9" * 4301,
                   "0" * 4299 + "7", "1.5", 2**63 - 1, 2**63 - 2, -2**63]

        def number():
            return r.choice((r.scalar, lambda: r.choice(numbers)))() if r.p(0.2) else r.randrange(5000)

        def line():
            return r.odd() if r.p(0.01) else r.choice(("+", "-", " ", "", "\\", "é")) + r.words(3)

        def hunk(most=8):
            return r.odd() if r.p(0.05) else r.some(oldStart=number, newStart=number, oldLines=number, lines=lambda: r.odd() if r.p(0.05) else r.few(most, line))
        cases = [[r.odd()] if r.p(0.05) else [r.few(5, hunk)] for _ in range(N)]
        for n in (599, 600, 601, 700):   # the cap, and what passes it: a hunk of no lines
            whole = {"oldStart": 1, "newStart": 1, "lines": [r.choice(("+", "-", " ")) + "x" for _ in range(n)]}
            cases += [[[whole]], [[whole, {"oldStart": 9, "newStart": 9, "lines": []}, hunk()]], [[{**whole, "lines": whole["lines"][:599]}, {"oldStart": 9, "newStart": 9}, whole]]]
        cases.append([[{"oldStart": 1, "newStart": 1, "lines": ["+" + "é👩‍💻" * 20000, "x" * 100000]}]])

        def meet(rows, sp):
            self.met["capped"] += len(rows) > 600
            for k in rows:
                self.met[k["sign"]] += 1
            hunks = [h for h in sp if isinstance(h, dict)] if isinstance(sp, list) else []
            self.met["no hunk read"] += bool(hunks) and not rows
            self.met["a text's number"] += bool(rows) and any(isinstance(h.get("oldStart"), str) for h in hunks)
        self.run_all("patch_rows", cases, K._patch_rows, ["_patch_rows"], meet, ("capped", "@", "+", "-", " ", "no hunk read", "a text's number"))

    def blocks(self, r, qs, labels):
        """A row's askAnswer, as tool_row makes it, and now and then not."""
        def block():
            b = {"question": r.choice(qs) if r.p(0.95) else r.odd(), "header": r.choice((None, None, *qs)) if r.p(0.95) else r.odd(), "multiSelect": r.p(0.5),
                 "options": [{"label": r.choice(labels) if r.p(0.97) else r.odd(), "description": ""} for _ in range(r.randrange(5))], "chosen": []}
            if r.p(0.05):
                b.pop(r.choice(list(b)))
            return b
        return r.few(3, block) if r.p(0.98) else [block(), r.odd()]

    def test_ask_fill_answers(self):
        r = R(self.seed)
        qs = ["Which?", " Which?\n", "Où, \"là\"=x?", "\x1cWhich?", "", "Color", "None", "5", "👩‍💻"]
        cases = []
        for _ in range(N):
            answers = {r.choice(qs): r.choice((r.words, r.scalar, lambda: r.few(3, lambda: r.texty(0.1)), lambda: r.odd()))() for _ in range(r.randrange(5))}
            cases.append([self.blocks(r, qs, WORDS), answers if r.p(0.98) else r.odd()])
        cases.append([[{"question": "q", "header": None, "chosen": []}], {"q": "é, " * 40000}])

        def python(blocks, answers):
            return [blocks, K._ask_fill_answers(blocks, answers)]

        def meet(_got, blocks, answers):
            keys = {str(k).strip() for k in answers}
            for b in blocks:
                self.met["filled" if b.get("chosen") else "not filled"] += 1
                self.met["several"] += len(b.get("chosen") or ()) > 1
                self.met["by header"] += bool(b.get("chosen")) and (b.get("question") or "").strip() not in keys
                self.met["a null or a number written"] += any(x in ("None", "True", "0", "1.5") for x in b.get("chosen") or ())
        self.run_all("ask_fill_answers", cases, python, ["_ask_fill_answers"], meet, ("filled", "not filled", "several", "by header", "a null or a number written"))

    def test_ask_fill_chosen(self):
        r = R(self.seed)
        qs, labels = ["Which?", " Which?\n", "Color", "", "é?"], ["Boston, MA", "A", "B", "A, B", "é", " B", "", "C,D"]

        def quote(t):
            a, b = r.choice(('""', '""', "“”", "“\"", "\"”", "””", "\"“"))
            return a + t + b

        def pair():
            gap = [r.choice(SPACES) for _ in range(2)]
            ans = r.choice(("", r.choice(labels), ", ".join(r.few(4, lambda: r.choice(labels))), ", ".join(r.few(4, lambda: r.choice(labels))), r.words(3), ",".join(r.few(3, lambda: r.choice(labels + SPACES)))))
            return quote(r.choice(qs)) + gap[0] + r.choice("=====:") + gap[1] + quote(ans)

        def output():
            out = r.choice((". ", ", ", "", " \"", " “")).join(r.few(4, pair))
            return "".join(c for c in out if not r.p(0.01)) if r.p(0.5) else "User has answered: " + out
        cases = [[self.blocks(r, qs, labels), output()] for _ in range(2 * N)]
        cases += [[[{"question": "q", "header": None, "multiSelect": True, "options": [{"label": "A"}], "chosen": []}], x] for x in (
            '"q"="%s"' % ("A, é" * 25000), "“" * 3000, "“" * 3000 + '"', '"q"' + " " * 100000 + '="A"', '"" ' * 30000 + '="A"')]

        def python(blocks, output):
            K._ask_fill_chosen(blocks, output)
            return blocks

        def meet(blocks, *_):
            for b in blocks:
                c = b.get("chosen")
                self.met["filled" if c else "not filled"] += 1
                self.met["split"] += len(c or ()) > 1
                self.met["whole, a label"] += bool(c) and bool(b.get("multiSelect")) and c[0] in ("Boston, MA", "C,D")
                self.met["whole, of labels"] += bool(c) and bool(b.get("multiSelect")) and c[0] == "A, B"
                self.met["whole, no label in it"] += bool(c) and bool(b.get("multiSelect")) and "," in c[0] and c[0] not in labels
                self.met["of several questions"] += bool(c) and len(blocks) > 1
        self.run_all("ask_fill_chosen", cases, python, ["_ask_fill_chosen"], meet, (
            "filled", "not filled", "split", "whole, a label", "whole, of labels", "whole, no label in it", "of several questions"))

    def test_thinking_tokens(self):
        r = R(self.seed)
        small = [x for x in SCALARS if type(x) is not int or x < 2**63]   # a count past i64 has no place in the answer
        cases = []
        for _ in range(N):
            def det():
                return r.odd() if r.p(0.1) else r.some(thinking_tokens=lambda: r.randrange(9000) if r.p(0.7) else r.choice((*small, [], {}, [1])))

            def usage():
                return r.odd() if r.p(0.1) else r.some(input_tokens=lambda: 1, output_tokens_details=det)
            cases.append([r.odd() if r.p(0.05) else r.some(id=lambda: r.odd() if r.p(0.1) else "msg_1", usage=usage)])

        def meet(n, _msg):
            self.met["some" if n else "none"] += 1
        self.run_all("thinking_tokens", cases, lambda msg: K._thought_tokens(msg, set()), ["_thought_tokens"], meet, ("some", "none"))
        self.assertEqual(ask([json.dumps({"fn": "thinking_tokens", "args": [{"id": "m", "usage": {"output_tokens_details": {"thinking_tokens": 2**70}}}]})]),
                         ['{"refused": "a count of tokens past i64"}'])

    def rows(self, r, most=9):
        """Rows as the build has them when the seams are stamped, mostly about interrupts."""
        def row():
            kind = r.choice(("user", "user", "user", "assistant", "assistant", "thinking", "tool", "compact", None))
            ev = {"kind": kind, "uuid": r.choice(("u%d" % r.randrange(30), "é", None, "")), "ts": STAMPS[min(11, len(out) + r.randrange(2))] if r.p(0.95) else r.choice(
                (None, "", "never", " " + STAMPS[3] + "\n", "2026-12-24T05:00:04-05:00", "2026-02-30T00:00:00Z", "2026-1-2T3:4:5Z", 7))}
            if kind == "user" or r.p(0.05):
                what = r.choice(("interruptMarker", "interruptMarker", "human", "romp", "rompSystem", "wedge"))
                ev[what] = True if r.p(0.95) else r.choice((0, 1, "", "x", False))
                ev["md"] = r.choice(("", "x", "The kernel restarted and cut this turn", "claude died mid-turn.", "kernel restarted and cut; died mid-turn", None)) if r.p(0.98) else r.odd()
                if what == "interruptMarker" and r.p(0.1):
                    ev["settleUuids"] = r.choice((["z", "u1"], ["z", "u1"], [], None, True))
                if what == "rompSystem" and r.p(0.8):
                    ev["romp"] = True
            if kind == "assistant" and r.p(0.8):
                ev["interruptSettle"] = r.p(0.9)
            if r.p(0.03):
                ev[r.choice(("settleUuids", "interruptCause", "interruptSpend", "_dropSettle"))] = r.choice((["z", "u1"], [], None, "spend", True))
            return ev
        out = []
        for _ in range(r.randrange(most + 1)):
            out.append(row())
        return out

    def test_stamp_interrupt_causes(self):
        r = R(self.seed)
        t0 = km.em.parse_z(STAMPS[0])

        def cut():
            c = r.some(rate=lambda: r.choice(("1,240", "", None, 5)), ceiling=lambda: r.choice(("1,000", "")))
            return {"t": t0 + r.choice((r.randrange(12), r.random() * 12)), **c} if r.p(0.97) else {**c, "t": r.choice((None, 0, 0.0, -5, "x", float("inf"), float("nan"), 1e300, 2**70, True))}
        cases = [[self.rows(r), [] if r.p(0.4) else r.few(2, cut)] for _ in range(4 * N)]
        cases += [[self.rows(r, 400), r.few(4, cut)] for _ in range(20)]

        def excuse(args):
            rows, cuts = args
            ts = [e["ts"] for e in rows if isinstance(e.get("ts"), str)] if cuts else []
            if any(re.search(r"\d", x) and not re.fullmatch(r"\s*\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)\s*", x) for x in ts):
                return "a timestamp"
            if any(e.get("md") and not isinstance(e["md"], str) for e in rows):
                return "a body that is no text"
            if any(isinstance(e.get("settleUuids"), str) for e in rows):
                return "uuids that are no list"
            return "a cut's time" if any(isinstance(c.get("t"), str) or abs(c.get("t") or 0) > 2**63 for c in cuts) else None

        came = [0]

        def python(rows, cuts):
            came[0] = len(rows)
            return K._stamp_interrupt_causes(rows, cuts)

        def meet(rows, *_):
            for e in rows:
                self.met[str(e.get("interruptCause"))] += 1
                self.met["settles named"] += isinstance(e.get("settleUuids"), list) and len(e["settleUuids"]) > 1
                self.met["settles joined"] += isinstance(e.get("settleUuids"), list) and "z" in e["settleUuids"] and len(e["settleUuids"]) > 2
                self.met["a number's rate"] += isinstance(e.get("interruptSpend"), dict) and e["interruptSpend"]["rate"] == 5
            self.met["dropped"] += len(rows) < came[0]
            self.met["twins"] += sum(e.get("interruptCause") == "spend" for e in rows) > 1
        self.run_all("stamp_interrupt_causes", cases, python, ["_stamp_interrupt_causes", "_drop_cut_settles", "_spend_cut_runs", "_ev_epoch"], meet,
                     ("spend", "restart", "crash", "None", "settles named", "settles joined", "dropped", "twins", "a number's rate"), excuse)

    def test_interrupt_settle(self):
        r = R(self.seed)
        text = "No response requested."
        cases = [[self.rows(r, 4), r.choice((text, text, " %s\n" % text, "\x1c%s\u2003" % text, "\u200b" + text, text[:-1], text.lower(), "", r.words())),
                  r.choice(("<synthetic>", "claude-opus-5-6", None, "", "synthetic"))] for _ in range(N)]

        def meet(got, _rows, _txt, model):
            self.met["%s, %s" % (got, "its own" if model == "<synthetic>" else "by the row before")] += 1
        self.run_all("interrupt_settle", cases, lambda rows, txt, model: K._interrupt_settle(rows, txt, {"message": {"model": model}}), ["_interrupt_settle"],
                     meet, ("True, its own", "True, by the row before", "False, its own", "False, by the row before"))

    def test_stamp_running_tools(self):
        r = R(self.seed)

        def row():
            return {"kind": r.choice(("tool", "tool", "tool", "user", None)), "ts": r.choice((*STAMPS, None, "", "é", "\uffff", "\U0001f600")),
                    **{k: r.scalar() for k in ("resultUuid", "isError", "agentRunning", "running", "desc") if r.p(0.25)}}
        cases = [[r.few(6, row), r.choice((STAMPS[5], "", STAMPS[0], "\uffff")), r.p(0.7)] for _ in range(N)]

        def python(rows, stop, is_open):
            K._stamp_running_tools(rows, stop, is_open)
            return rows

        def meet(rows, *_):
            for e in rows:
                if type(e.get("running")) is bool:
                    self.met[str(e["running"])] += 1
        self.run_all("stamp_running_tools", cases, python, ["_stamp_running_tools"], meet, ("True", "False"))

    def test_uniq_event_uuids(self):
        r = R(self.seed)

        def row():
            e = r.some(kind=lambda: r.choice((*sorted(km._OVERLAY_KINDS), "user", "tool", "Todo", None, "x")) if r.p(0.98) else r.odd(), md=lambda: r.choice(("a", "é👩‍💻", r.scalar())),
                       key=lambda: "old", nested=lambda: [{"z": r.scalar(), "a": {"é": 1, "z": 2, "\uffff": 3, "\U0001f600": 4}}])
            if r.p(0.8):
                e["uuid"] = r.choice(("u1", "u2", "todo", "u1#2", None, "", 0)) if r.p(0.99) else r.odd()
            return e
        cases = [[r.few(7, row)] for _ in range(N)] + [[[{"kind": "tool", "output": "é👩‍💻\n" * 15000}, {"b": 1, "a": "x" * 100000}]]]

        def excuse(args):
            return "a uuid that is no text" if any(e.get("uuid") and not isinstance(e["uuid"], str) for e in args[0]) else None

        def python(rows):
            K._uniq_event_uuids(rows)
            return rows

        def meet(rows, *_):
            for e in rows:
                u = str(e["uuid"])
                self.met["overlay" if u in km._OVERLAY_KINDS else "digest" if u.startswith("ev:") else "its own"] += 1
                self.met["numbered"] += "#" in e.get("key", "")
                self.met["third"] += e.get("key", "").endswith("#3")
        self.run_all("uniq_event_uuids", cases, python, ["_uniq_event_uuids"], meet, ("overlay", "digest", "its own", "numbered", "third"), excuse,
                     never=("except Exception:", 'u = "ev:%d" % (len(prefix) + i)'))


if __name__ == "__main__":
    unittest.main()
