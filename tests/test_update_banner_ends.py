#!/usr/bin/env python3
"""Every end of a clicked Update ends the banner's wait (the user 2026-12-23: a Rust-only update converged in place, nothing
restarted, and "romp is updating" stood for good; and since the offer's slot was never cleared, each page load offered the same
commit again). The kernel half drives the real routes with the converge stubbed; the banner half runs its own script in node."""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock
from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "test-token-DO-NOT-USE")
os.environ["ROMP_MANAGER_PORT"] = "1"               # a dead port: an unstubbed converge dials nothing real
os.environ.update(ROMP_POSTAL_PORT="1", ROMP_POSTAL_PEERS="0", ROMP_POSTAL_CLIENT_ONLY="1")   # and no mail bus either
km = load_source("romp_kernel_banner_ends", os.path.join(BIN, "romp-kernel"))
SHA = "aaaa1111"


class ClickedConverge(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), km.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close); self.addCleanup(self.srv.shutdown)
        self.pushed = []
        for name, value in (("_send_to_app", lambda app, m: self.pushed.append(m)), ("_sync_notice", lambda *a, **k: None),
                            ("_audit_restart_request", lambda *a, **k: None), ("_checkout_sha", lambda: SHA)):
            p = mock.patch.object(km, name, value); p.start(); self.addCleanup(p.stop)
        self.reset(); self.addCleanup(self.reset)
        km._MAIN_DRIFT[0] = SHA

    def reset(self):
        km._MAIN_DRIFT[:] = ["", ""]
        km._REBUILT_FOR[0] = km._UPDATE_AVAIL[0] = km._UPDATE_STATE[0] = km._INPLACE_TRIED[0] = ""
        km._CLICKED_CONVERGE.update(state="", why="", slots=("", ""))

    def ask(self, path, post=False):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.srv.server_address[1], path), method="POST" if post else "GET",
                                     data=b"{}" if post else None, headers={"X-Romp-Token": km.TOKEN})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def click(self, converge):
        """Update clicked with `converge` in _run_main_update's place: /update-check while it runs, and once it has ended."""
        go, calls = threading.Event(), []

        def run(kind, immediate=True, manager_port=None, target=""):
            calls.append((kind, immediate, target))
            go.wait(5)
            return converge()
        with mock.patch.object(km, "_run_main_update", run):
            self.assertEqual(self.ask("/update", post=True), (200, {"ok": True, "state": "converging"}))
            during = self.ask("/update-check")[1]
            self.assertEqual(self.ask("/update", post=True)[0], 200, "a second click joins the wait")
            go.set()
            for _ in range(500):
                if km._CLICKED_CONVERGE["state"] != "running":
                    break
                time.sleep(0.01)
        self.assertEqual(len(calls), 1, "one converge, however many clicks")
        self.assertEqual((during["state"], during["inplace"], during["failed"]), ("running", False, ""))
        return calls[0], self.ask("/update-check")[1]

    def test_a_converge_in_place_is_told_to_the_waiting_page(self):
        def in_place():
            km._REBUILT_FOR[0] = SHA
            return True
        call, after = self.click(in_place)
        self.assertEqual(call, ("pull", True, SHA))
        self.assertEqual((after["inplace"], after["state"], after["failed"]), (True, "", ""))

    def test_a_restart_keeps_the_page_waiting_for_the_new_boot(self):
        _, after = self.click(lambda: True)
        self.assertEqual((after["inplace"], after["failed"]), (False, ""))

    def test_a_refusal_is_told_and_the_button_tries_the_same_commit_again(self):
        def refuse():
            km._MAIN_UPDATE_WHY[0] = "the romp checkout has uncommitted work"
            km._MAIN_DRIFT[0] = ""                       # as every refusal does
            return False
        _, after = self.click(refuse)
        self.assertEqual((after["failed"], after["inplace"]), ("the romp checkout has uncommitted work", False))
        call, _ = self.click(refuse)
        self.assertEqual(call, ("pull", True, SHA), "not a 409 that reads as already done")

    def test_a_crash_is_a_failure_too(self):
        def boom():
            raise RuntimeError("no disk")
        with mock.patch.object(km.sys, "stderr"):
            _, after = self.click(boom)
        self.assertIn("no disk", after["failed"])

    def test_a_release_updates_wait_never_reads_an_older_converges_end(self):
        km._CLICKED_CONVERGE.update(state="failed", why="old")
        km._UPDATE_AVAIL[0] = "v9.9.9"
        with mock.patch.object(km, "_run_update", lambda tag: km._UPDATE_STATE.__setitem__(0, "running") or True):
            self.assertEqual(self.ask("/update", post=True)[0], 200)
        after = self.ask("/update-check")[1]
        self.assertEqual((after["state"], after["failed"], after["inplace"]), ("running", "", False))

    def test_the_real_pull_in_place_leaves_no_offer_behind(self):
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(km.subprocess, "run", return_value=ok), mock.patch.object(km, "_kernel_sha", return_value="bbbb2222"), \
                mock.patch.object(km, "_kernel_code_changed", return_value=False), mock.patch.object(km, "_rebuild_dist", return_value=(True, "")), \
                mock.patch.object(km, "_converge_classes", return_value={"bus": [], "skip": ["rust/x.rs"], "ast_equal": []}):
            km._converge_clicked("pull", SHA, "1")
        self.assertEqual(km._CLICKED_CONVERGE["state"], "inplace")
        self.assertEqual(self.ask("/update-check")[1]["driftSha"], "", "a page load offers nothing")

    def test_a_standing_slot_for_the_served_commit_is_cleared_by_the_next_check(self):
        km._REBUILT_FOR[0] = SHA
        km._MAIN_DRIFT[:] = [SHA, ""]
        with mock.patch.object(km, "_update_checks_off", return_value=False), mock.patch.object(km, "_update_mode", return_value="ask"), \
                mock.patch.object(km, "_main_tracking", return_value=True), mock.patch.object(km, "_origin_main_sha", return_value=SHA), \
                mock.patch.object(km, "_kernel_sha", return_value="bbbb2222"):
            km._main_drift_check()
        self.assertEqual((km._MAIN_DRIFT, self.pushed), (["", ""], []))


NODE = r"""
var els={},reloads=0,timers=[],answers=JSON.parse(process.argv[1]);
function el(){return {textContent:'',hidden:false,disabled:false,on:{},classList:{s:{},add:function(c){this.s[c]=1;},remove:function(c){delete this.s[c];}}};}
var box=el(),msg=el(),go=el(),dm=el();box.querySelector=function(){return msg;};
global.document={getElementById:function(i){return {rupd:box,'rupd-go':go,'rupd-dismiss':dm}[i];}};
global.window={};global.location={reload:function(){reloads++;}};
global.setTimeout=function(f){timers.push(f);};
global.fetch=function(u,o){var a=o&&o.method==='POST'?{ok:true}:(answers.length>1?answers.shift():answers[0]);
return Promise.resolve({ok:true,json:function(){return Promise.resolve(a);},text:function(){return Promise.resolve('');}});};
%s
var tick=function(){return new Promise(function(r){setImmediate(r);});};
(async function(){for(var i=0;i<5;i++)await tick();
var offered=!!box.classList.s.show;go.onclick();
for(var k=0;k<4;k++){for(var i=0;i<8;i++)await tick();var t=timers;timers=[];t.forEach(function(f){f();});}
console.log(JSON.stringify({offered:offered,reloads:reloads,text:msg.textContent,go:!go.hidden&&!go.disabled}));process.exit(0);})();
"""


@unittest.skipUnless(shutil.which("node"), "node runs the banner's script")
class TheBanner(unittest.TestCase):
    def run_banner(self, *polls):
        base = {"boot": "b1", "mode": "ask", "state": "", "failed": "", "updated": "", "inplace": False}
        first = dict(base, drift="pull", driftSha=SHA)
        answers = [first] + [dict(base, **p) for p in polls]
        r = subprocess.run(["node", "-e", NODE % km._UPD_JS, json.dumps(answers)], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["offered"], "the page load offered the commit")
        return out

    def test_it_waits_while_the_update_runs(self):
        out = self.run_banner({"state": "running"})
        self.assertEqual(out["reloads"], 0)
        self.assertIn("Updating romp", out["text"])

    def test_an_update_served_in_place_reloads_the_page(self):
        self.assertGreaterEqual(self.run_banner({"state": "running"}, {"inplace": True})["reloads"], 1)

    def test_a_new_boot_reloads_the_page(self):
        self.assertGreaterEqual(self.run_banner({"state": "running"}, {"boot": "b2"})["reloads"], 1)

    def test_a_refusal_ends_the_wait_and_gives_the_button_back(self):
        out = self.run_banner({"state": "running"}, {"failed": "the checkout has uncommitted work"})
        self.assertEqual((out["reloads"], out["go"]), (0, True))
        self.assertIn("uncommitted work", out["text"])


if __name__ == "__main__":
    unittest.main()
