#!/usr/bin/env python3
"""Self-test for the inbox fold rule (one live event per session + kind).

Run: python3 bin/selftest_inbox.py   (wired into bin/selfcheck.py / CI)

Why this is a safety rule and not cosmetics: the event ids on the card are the
**ack handles** (`bin/inbox.py ack <id>`), so an event that stops appearing on the
card but stays in `inbox/pending.jsonl` is never retired — it keeps counting in
`pendingCount`, keeps riding the heartbeat, and comes back on every later card as
if it were news. Folding is therefore only allowed together with *recording*: the
folded event must land in `inbox/handled.jsonl` with `foldedInto` naming its
survivor.
"""
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILED = []


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "bin", name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


inbox = load("inbox")


def check(name, got, want):
    if got != want:
        FAILED.append(f"{name}: got {got!r}, want {want!r}")
    print(f"  {'ok  ' if got == want else 'FAIL'} {name}")


def ev(eid, kind, sid, ms, prio="low"):
    return {"id": eid, "kind": kind, "sessionId": sid, "detectedAtMs": ms, "priority": prio}


print("one survivor per (session, kind)")
rows = [ev("e1", "awaiting_user", "s1", 1000),
        ev("e2", "awaiting_user", "s1", 2000),
        ev("e3", "awaiting_user", "s1", 3000)]
keep, folded = inbox.fold_superseded(rows)
check("the newest of three survives", [e["id"] for e in keep], ["e3"])
check("the other two are folded", [e["id"] for e in folded], ["e1", "e2"])
check("folded events point at their survivor", {e["foldedInto"] for e in folded}, {"e3"})
check("folding is recorded, not dropped",
      all("foldedReason" in e and "handledAtMs" in e for e in folded), True)

print("sessions and kinds stay apart")
rows = [ev("a1", "awaiting_user", "s1", 1000),
        ev("a2", "awaiting_user", "s2", 2000),
        ev("a3", "new_session", "s1", 3000),
        ev("a4", "approval_pending", "s1", 4000, "high")]
keep, folded = inbox.fold_superseded(rows)
check("nothing folds when every (session, kind) is unique",
      [e["id"] for e in keep], ["a1", "a2", "a3", "a4"])
check("no folds recorded", folded, [])

print("run-level facts are never folded")
rows = [ev("r1", "run_error", "s1", 1000, "high"),
        ev("r2", "run_error", "s1", 2000, "high"),
        ev("f1", "failed_run", "s1", 3000, "high"),
        ev("f2", "failed_run", "s1", 4000, "high")]
keep, _ = inbox.fold_superseded(rows)
check("two failures stay two facts", [e["id"] for e in keep], ["r1", "r2", "f1", "f2"])

print("the survivor is chosen by time, not by position")
rows = [ev("o1", "awaiting_user", "s1", 9000), ev("o2", "awaiting_user", "s1", 100)]
keep, folded = inbox.fold_superseded(rows)
check("the later event survives wherever it sits", [e["id"] for e in keep], ["o1"])
check("the earlier one is folded", [e["id"] for e in folded], ["o2"])

print("no kinds = no folding (the config off-switch)")
rows = [ev("k1", "awaiting_user", "s1", 1000), ev("k2", "awaiting_user", "s1", 2000)]
keep, folded = inbox.fold_superseded(rows, kinds=())
check("everything is kept", [e["id"] for e in keep], ["k1", "k2"])
check("nothing folded", folded, [])

print("apply_fold writes both sides, and is idempotent")
d = tempfile.mkdtemp(prefix="selftest-inbox-")
p = os.path.join(d, "pending.jsonl")
h = os.path.join(d, "handled.jsonl")
with open(p, "w", encoding="utf-8") as fh:
    for e in [ev("p1", "awaiting_user", "s1", 1000), ev("p2", "awaiting_user", "s1", 2000),
              ev("p3", "awaiting_user", "s2", 3000)]:
        fh.write(json.dumps(e) + "\n")
keep, folded = inbox.apply_fold(pending_path=p, handled_path=h, now_ms=42)
check("one live event per session", [e["id"] for e in keep], ["p2", "p3"])
check("the folded event left pending.jsonl",
      [json.loads(ln)["id"] for ln in open(p, encoding="utf-8") if ln.strip()], ["p2", "p3"])
check("the folded event landed in handled.jsonl",
      [json.loads(ln)["id"] for ln in open(h, encoding="utf-8") if ln.strip()], ["p1"])
check("handledAtMs is the caller's clock",
      json.loads(open(h, encoding="utf-8").readline())["handledAtMs"], 42)
keep2, folded2 = inbox.apply_fold(pending_path=p, handled_path=h)
check("a second fold has nothing to do", folded2, [])
check("pending is unchanged by it", [e["id"] for e in keep2], ["p2", "p3"])
check("handled.jsonl was not appended again",
      len(open(h, encoding="utf-8").read().strip().splitlines()), 1)
shutil.rmtree(d, ignore_errors=True)

print("ack retires the given ids only, and records them")
d = tempfile.mkdtemp(prefix="selftest-inbox-")
p = os.path.join(d, "pending.jsonl")
h = os.path.join(d, "handled.jsonl")
with open(p, "w", encoding="utf-8") as fh:
    for e in [ev("a1", "awaiting_user", "s1", 1000), ev("a2", "awaiting_user", "s2", 2000),
              ev("a3", "run_error", "s1", 3000, "high")]:
        fh.write(json.dumps(e) + "\n")
moved, kept = inbox.ack({"a1"}, pending_path=p, handled_path=h, now_ms=7)
check("only the named event is retired", [e["id"] for e in moved], ["a1"])
check("the rest stay pending", [e["id"] for e in kept], ["a2", "a3"])
check("pending.jsonl agrees",
      [json.loads(ln)["id"] for ln in open(p, encoding="utf-8") if ln.strip()], ["a2", "a3"])
check("the retired event is auditable in handled.jsonl",
      [(json.loads(ln)["id"], json.loads(ln)["handledAtMs"])
       for ln in open(h, encoding="utf-8") if ln.strip()], [("a1", 7)])
inbox.ack(set(), pending_path=p, handled_path=h, all_rows=True, now_ms=8)
check("ack-all retires everything",
      [json.loads(ln)["id"] for ln in open(p, encoding="utf-8") if ln.strip()], [])
check("and appends only what it moved",
      len(open(h, encoding="utf-8").read().strip().splitlines()), 3)
shutil.rmtree(d, ignore_errors=True)

print("an ack for an id that is not in pending fails loudly instead of saying 'acked 0'")
d = tempfile.mkdtemp(prefix="selftest-inbox-ack-")
p = os.path.join(d, "pending.jsonl")
h = os.path.join(d, "handled.jsonl")
with open(p, "w", encoding="utf-8") as fh:
    fh.write(json.dumps(ev("b1", "awaiting_user", "s1", 1000)) + "\n")
out, err = io.StringIO(), io.StringIO()
rc = inbox.cmd_ack(["nope-not-here"], pending_path=p, handled_path=h, out=out, err=err)
check("a stale id exits non-zero", rc, 1)
check("and says which id was not found", "nope-not-here" in err.getvalue(), True)
check("the live event is untouched",
      [json.loads(ln)["id"] for ln in open(p, encoding="utf-8") if ln.strip()], ["b1"])
check("nothing was written into handled.jsonl", os.path.exists(h), False)
rc = inbox.cmd_ack(["b1"], pending_path=p, handled_path=h, out=io.StringIO(), err=io.StringIO())
check("a real id still exits zero", rc, 0)
check("and retires it",
      [json.loads(ln)["id"] for ln in open(p, encoding="utf-8") if ln.strip()], [])
shutil.rmtree(d, ignore_errors=True)

print("one argument carrying several ids retires them all (zsh does not word-split)")
d = tempfile.mkdtemp(prefix="selftest-inbox-ack-many-")
p = os.path.join(d, "pending.jsonl")
h = os.path.join(d, "handled.jsonl")
with open(p, "w", encoding="utf-8") as fh:
    for sid in ("c1", "c2", "c3"):
        fh.write(json.dumps(ev(sid, "awaiting_user", "s1", 1000)) + "\n")
out, err = io.StringIO(), io.StringIO()
rc = inbox.cmd_ack(["c1 c2"], pending_path=p, handled_path=h, out=out, err=err)
check("a space-joined argument is split, not passed through", rc, 0)
check("both named events are retired",
      [json.loads(ln)["id"] for ln in open(p, encoding="utf-8") if ln.strip()], ["c3"])
check("and both are recorded in handled.jsonl",
      [json.loads(ln)["id"] for ln in open(h, encoding="utf-8") if ln.strip()], ["c1", "c2"])
check("it does not claim a success it did not have", "acked 2" in out.getvalue(), True)
shutil.rmtree(d, ignore_errors=True)

print("acking a task_review retires the review without pretending it was done")
# 2026-12-09: `每日日记摘要` was reviewed at 00:22 and its event acked, and the card
# showed the *identical* event again at 01:26. The ack retired the event but left
# `reviewPending` set, and `collect()`'s guard only suppresses while that flag is
# set — so an acked review came back as news. An ack must clear the flag and must
# NOT touch the counter: the runs behind it are still unreviewed.
d = tempfile.mkdtemp(prefix="selftest-inbox-review-")
p = os.path.join(d, "pending.jsonl")
h = os.path.join(d, "handled.jsonl")
review = dict(ev("r1", "task_review", "", 1000, prio="medium"),
              detail={"task_id": "tsk_demo", "taskName": "演示任务"})
with open(p, "w", encoding="utf-8") as fh:
    fh.write(json.dumps(review) + "\n")
taskruns = load("taskruns")
inbox.set_taskruns_module(taskruns)
tr = os.path.join(d, "taskruns.json")
with open(tr, "w", encoding="utf-8") as fh:
    json.dump({"tasks": {"tsk_demo": {"name": "演示任务", "seenRunIds": ["g1"],
                                      "runsSinceReview": 1, "lastReviewMs": 500,
                                      "reviewPending": True, "reviewEmittedRuns": 1,
                                      "failureStreak": 0}}}, fh)
_saved = (taskruns.STATE_PATH, inbox.TASKRUNS_MOD)
taskruns.STATE_PATH = tr
try:
    moved, kept = inbox.ack({"r1"}, pending_path=p, handled_path=h, now_ms=2000)
finally:
    taskruns.STATE_PATH, inbox.TASKRUNS_MOD = _saved
rec = json.load(open(tr, encoding="utf-8"))["tasks"]["tsk_demo"]
check("the event is retired", [e["id"] for e in moved], ["r1"])
check("and nothing is left pending", kept, [])
check("the pending-review flag is cleared", rec["reviewPending"], False)
check("but the runs stay unreviewed", rec["runsSinceReview"], 1)
check("and the review stamp is not moved", rec["lastReviewMs"], 500)
# A task_review with no task id must not break the ack.
d2 = tempfile.mkdtemp(prefix="selftest-inbox-review-noid-")
p2 = os.path.join(d2, "pending.jsonl")
h2 = os.path.join(d2, "handled.jsonl")
with open(p2, "w", encoding="utf-8") as fh:
    fh.write(json.dumps(dict(ev("r2", "task_review", "", 1000), detail={})) + "\n")
inbox.ack({"r2"}, pending_path=p2, handled_path=h2, now_ms=3000)
check("a task_review without a task id still retires",
      [json.loads(ln)["id"] for ln in open(p2, encoding="utf-8") if ln.strip()], [])
shutil.rmtree(d, ignore_errors=True)
shutil.rmtree(d2, ignore_errors=True)

print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for f in FAILED:
        print("  " + f)
    sys.exit(1)
print("selftest_inbox: all checks passed")
