#!/usr/bin/env python3
"""The finished cards of more than a week ago stand behind one line (ui/webview/feed-older.ts, the user 2027-01-01), on the real page: the
line sits under the Completed header side by side and on a phone's width, a real click opens and folds it, and a jump draws its one card.
What is built and counted is pinned without a browser in ui/webview/feed-render-incremental.test.ts. Screenshots with FEED_OLDER_SHOTS=<prefix>.
Skips where there is no browser. All fixtures synthetic."""
import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import test_feed_thread_fold_columns_served as ff   # noqa: E402  its kernel and page (the module: an imported TestCase would run here again)

DRIVER = r"""
import { createRequire } from "node:module";
import fs from "node:fs";
const { chromium } = createRequire(process.env.EXT_PKG)("playwright");
const cfg = JSON.parse(fs.readFileSync(process.env.CFG, "utf8"));
let browser;
try { browser = await chromium.launch(); } catch (e) { console.error("browser-launch-failed: " + e); process.exit(3); }
const out = { errors: [] }, now = Math.floor(Date.now() / 1000);
const who = [["web", "#1EA1EB"], ["api", "#CC6633"], ["tests", "#33AA66"]].map(([name, bg], i) => ({ sid: `aaaaaaaa-1111-2222-3333-00000000000${i}`, name, color: { bg, fg: "#ffffff" } }));
const ask = (i, column, text, ago) => ({ itemId: `cccccccc-1111-2222-3333-${String(i).padStart(12, "0")}`, ...who[i % 3], text, t: now - ago, live: true, turnId: "turn-" + i, trgb: [30, 161, 235], column, tree: [] });
const asks = [ask(1, "working", "notes-api: draft the search index", 60), ask(2, "needs_input", "notes-api: pick the retry policy", 300), ask(3, "completed", "notes-api: tune the retry curve", 7200), ask(4, "completed", "notes-api: write the README", 90000),
              ...Array.from({ length: 120 }, (_, i) => ask(10 + i, "completed", "notes-api: an old task, number " + i, 86400 * (8 + i)))];
const payload = { type: "feed", now, nowAt: now * 1000, asks, sessions: who, order: who.map((w) => w.sid), selfHost: "TESTHOST" };
for (const [kind, width, height] of [["wide", 1100, 560], ["phone", 390, 780]]) {
  const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2 });
  page.on("pageerror", (e) => out.errors.push(String(e && e.stack || e).slice(0, 400)));
  await page.goto(cfg.feed);
  await page.waitForFunction(() => document.readyState === "complete" && typeof window.acquireVsCodeApi === "function", null, { timeout: 20000 });
  await page.waitForTimeout(500);
  const deliver = (m) => page.evaluate((m) => { window.dispatchEvent(new MessageEvent("message", { data: m })); }, m);
  const look = () => page.evaluate(() => {
    const b = document.getElementById("feed-older"), r = b.getBoundingClientRect(), h = b.previousElementSibling.getBoundingClientRect();
    return { words: b.textContent, shown: r.width > 0 && r.height > 0, gap: Math.round(r.top - h.bottom), tall: Math.round(r.height), count: document.getElementById("col-completed-count").textContent,
             cards: document.querySelectorAll("#col-completed-list [data-key^='a:']").length, heads: document.querySelectorAll("#col-completed-list .feed-sess-head").length, nodes: document.querySelectorAll("#feed-cols *").length };
  });
  await deliver(payload);
  await page.waitForSelector("#feed-older", { timeout: 10000 });
  const r = out[kind] = { folded: await look() };
  if (cfg.shots) await page.screenshot({ path: cfg.shots + "-" + kind + ".png" });
  const t0 = Date.now(); await page.click("#feed-older"); r.open = await look(); r.openMs = Date.now() - t0;
  if (cfg.shots) await page.screenshot({ path: cfg.shots + "-" + kind + "-open.png" });
  await deliver(payload);
  await page.click("#feed-older"); r.again = await look();
  await deliver({ romp: "revealCard", itemId: asks[50].itemId, sid: asks[50].sid });
  await page.waitForTimeout(300);
  r.jump = { ...(await look()), there: await page.evaluate((id) => { const c = document.querySelector(`[data-key="a:${id}"]`); return !!c && c.classList.contains("reveal-pulse"); }, asks[50].itemId) };
  await page.close();
}
fs.writeSync(1, "RESULT:" + JSON.stringify(out) + "\n");
await browser.close();
process.exit(0);
"""


class OlderCards(unittest.TestCase):
    setUpClass = classmethod(lambda cls: ff.ServedFoldIsPerColumn.setUpClass.__func__(cls))
    tearDownClass = classmethod(lambda cls: ff.ServedFoldIsPerColumn.tearDownClass.__func__(cls))

    def test_the_line_opens_folds_and_lets_a_jump_through_at_both_widths(self):
        cfg, driver = os.path.join(self.lab, "cfg-older.json"), os.path.join(self.lab, "driver-older.mjs")
        with open(cfg, "w") as f:
            json.dump({"feed": "http://127.0.0.1:%d/feed?token=%s" % (self.port, self.token), "shots": os.environ.get("FEED_OLDER_SHOTS", "")}, f)
        with open(driver, "w") as f:
            f.write(DRIVER)
        p = subprocess.run(["node", driver], capture_output=True, text=True, timeout=200, env=dict(os.environ, EXT_PKG=os.path.join(ff.EXT, "package.json"), CFG=cfg))
        if p.returncode == 3:
            raise unittest.SkipTest("no playwright browser on this box")
        self.assertEqual(p.returncode, 0, p.stdout[-2000:] + p.stderr[-2000:])
        r = json.loads(next(ln for ln in p.stdout.splitlines() if ln.startswith("RESULT:"))[len("RESULT:"):])
        self.assertEqual(r["errors"], [])
        for kind in ("wide", "phone"):
            x = r[kind]
            if os.environ.get("FEED_OLDER_SHOTS"):
                print(kind, json.dumps(x))
            self.assertEqual((x["folded"]["words"], x["folded"]["shown"], x["folded"]["cards"], x["folded"]["count"]), ("▸ 120 older finished cards", True, 2, "122"), kind)
            self.assertLess(abs(x["folded"]["gap"]), 12, "right under the header")
            self.assertEqual((x["open"]["words"], x["open"]["cards"], x["open"]["count"]), ("▾ 120 older finished cards", 122, "122"), kind)
            self.assertEqual((x["again"]["words"], x["again"]["cards"]), ("▸ 120 older finished cards", 2), kind)
            self.assertEqual((x["jump"]["words"], x["jump"]["cards"], x["jump"]["there"]), ("▸ 119 older finished cards", 3, True), kind)
            self.assertGreater(x["open"]["nodes"], 5 * x["folded"]["nodes"], kind)


if __name__ == "__main__":
    unittest.main()
