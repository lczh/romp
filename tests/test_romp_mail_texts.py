#!/usr/bin/env python3
"""The mail service's words in Rust (rust/crates/romp-mail/src/texts.rs) are the ones in postal/postal_service.py, and the fingerprint
beside them is that file's. Both are written by scripts/mail_texts.py; any change of the Python file fails here until it has been run.
Needs no Rust."""
import os
import tempfile
import unittest

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()                # as every module that loads romp code (test_state_isolation_order.py)
os.environ.pop("ROMP_STATE_DIR", None)
REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
mt = load_source("romp_mail_texts", os.path.join(REPO, "scripts", "mail_texts.py"))


class Texts(unittest.TestCase):
    def test_the_rust_texts_are_the_python_files(self):
        self.assertTrue(mt.TARGET.read_text(encoding="utf-8") == mt.generate(mt.SOURCE.read_bytes()),
                        "texts.rs is not of the postal_service.py that is here now: look whether rust/crates/romp-mail must change with it, then run scripts/mail_texts.py")

    def test_the_fingerprint_is_the_length_and_fnv_1a(self):
        self.assertEqual([mt.fingerprint(b) for b in (b"", b"a", b"foobar")], ["0 cbf29ce484222325", "1 af63dc4c8601ec8c", "6 85944171f73967e8"])
        self.assertNotEqual(mt.generate(mt.SOURCE.read_bytes() + b"\n"), mt.TARGET.read_text(encoding="utf-8"), "a change of no text is still a change")

    def test_a_text_that_is_gone_or_no_longer_alone_stops_the_script(self):
        src = mt.SOURCE.read_text(encoding="utf-8")
        for changed in (src.replace("no session identity resolved, and anonymous ", "no identity, and anonymous "),
                        src.replace("def cli_inbox(peek=False):", "def cli_inbox(peek=False):\n    'can\\'t tell which session, twice'; x = \"can't tell which session\"")):
            with self.assertRaises(SystemExit):
                mt.generate(changed.encode())


if __name__ == "__main__":
    unittest.main()
