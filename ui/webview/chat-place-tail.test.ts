// A page that is caught up follows its session when it works elsewhere (2027-01-01): the directory, branch, work tree, repository, forks and
// why the mail is off ride a chatTail when they moved (kernel _chat_place, executed in tests/test_chat_place_tail.py). This pins the page's
// half; until then only a full frame brought them, and a page open for days showed the branch of the day it connected. Source pins (no jsdom
// for the chat renderer).
import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";

const RENDER = fs.readFileSync(path.resolve(process.cwd(), "..", "ui", "webview", "render.ts"), "utf8");
const KERNEL = fs.readFileSync(path.resolve(process.cwd(), "..", "kernel", "kernel.py"), "utf8");
const FED = fs.readFileSync(path.resolve(process.cwd(), "..", "ui", "webview", "federation.ts"), "utf8");
const tail = RENDER.split("function chatTail(msg: any) {")[1].split("\n}")[0];
const FIELDS = ["cwd", "gitBranch", "workTree", "githubRepo", "branches", "mailOffWhy"];

test("the page takes over every field the kernel sends of a session's place, and keeps its own where the tail has none", () => {
  const list = KERNEL.match(/_CHAT_PLACE = \(([^)]*)\)/)![1].match(/"(\w+)"/g)!.map((x) => x.slice(1, -1));
  assert.deepEqual(list, FIELDS);
  const taken = tail.split('if ("gitBranch" in msg) {')[1].split("\n  }")[0];
  for (const f of FIELDS) assert.match(taken, new RegExp(`s\\.${f} = [^;]*msg\\.${f}`), f);
});

test("a full frame stores the forks as well: the parent's chip reads them off the session", () => {
  assert.match(RENDER, /branches: \("branches" in msg\) \? \(msg\.branches \|\| undefined\) : \(prev \? prev\.branches : undefined\),/);
  assert.match(RENDER, /const kids = \(sessions\.get\(sid\)\?\.branches \|\| \[\]\)/);
});

test("a full frame's null is a value: a work tree that was left does not stay on the page", () => {
  for (const [f, none] of [["cwd", '""'], ["gitBranch", '""'], ["workTree", "null"]])
    assert.ok(RENDER.includes(`${f}: ("${f}" in msg) ? (msg.${f} || ${none}) : (prev ? prev.${f} : ${none}),`), f);
});

test("a fork's chip follows its name, and a linked machine's fork is named as its tab is", () => {
  assert.match(RENDER, /if \(have\) \{ nameBranchChip\(have, k\); continue; \}/);
  assert.match(FED, /const OBJ_SID = \[[^\]]*"branches"/);
});

test("both of the kernel's deltas carry them when they moved", () => {
  assert.equal((KERNEL.match(/if _chat_place_rides\(c, sid, m\):[^\n]*\n\s*tail\.update\(_chat_place\(m\)\)/g) || []).length, 2);
});
