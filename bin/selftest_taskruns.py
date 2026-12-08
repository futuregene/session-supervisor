#!/usr/bin/env python3
"""Selftest for taskruns.py — the scheduled-task reflection trigger.

Runs on synthetic ledgers (no `future` calls, no repo state touched): the point is
that a run becomes an event exactly once, that a task's first sighting is a
baseline rather than a flood of history, and that a review is *asked for* after N
runs without anyone having to remember it.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'ok' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def load():
    spec = importlib.util.spec_from_file_location("taskruns", ROOT / "bin" / "taskruns.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.STATE_PATH = pathlib.Path(tempfile.mkdtemp(prefix="taskruns-")) / "state.json"
    mod.DIGEST_DIR = mod.STATE_PATH.parent / "digests"
    return mod


T = {"id": "tsk_demo", "name": "演示任务", "enabled": True,
     "trigger": "every 60m", "sessionRetention": "delete"}


def run(rid, status="completed", text="done", ver=1, err=None, started=1_800_000_000_000):
    return {"id": rid, "status": status, "resultSummary": text, "promptVersion": ver,
            "errorMessage": err, "startedAt": started,
            "finishedAt": (started + 60_000) if started else None}


def feed(mod, runs, state, now_ms, cfg=None):
    """`collect` with the CLI replaced by a fixed ledger."""
    mod.fetch_tasks = lambda _cfg: ([T], "")
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(runs))  # newest first
    return mod.collect(cfg or {"task_review_every_runs": 3, "task_poll_seconds": 0},
                       state=state, now_ms=now_ms, force=True, fetch=True)


def main() -> int:
    mod = load()
    # 1. first sight is a baseline: history produces no events and no review debt
    st = {}
    ev, st = feed(mod, [run("r1"), run("r2", "failed", err="502")], st, 1_000)
    check("first sight: no events for history", ev == [], f"{ev}")
    check("first sight: review counter starts at zero",
          st["tasks"]["tsk_demo"]["runsSinceReview"] == 0)
    check("first sight: history marked seen",
          set(st["tasks"]["tsk_demo"]["seenRunIds"]) == {"r1", "r2"})

    # 2. a new failing run is one high event, keyed by run id
    ev, st = feed(mod, [run("r1"), run("r2", "failed", "502-upstream", err="502")], st, 2_000)
    ev, st = feed(mod, [run("r1"), run("r2", "failed", "502-upstream", err="502"), run("r3", "failed", "502-down", err="502")], st, 3_000)
    check("new failure -> one task_run_failed",
          [e["kind"] for e in ev] == ["task_run_failed"], f"{[e['kind'] for e in ev]}")
    check("failure carries the run id and error",
          ev and ev[0]["detail"].get("runId") == "r3" and "502" in ev[0]["detail"].get("error", ""))
    check("failure event is high priority", ev and ev[0]["priority"] == "high")

    # 3. the same run polled again is not a second event
    ev2, st = feed(mod, [run("r1"), run("r2", "failed"), run("r3", "failed")], st, 4_000)
    check("re-poll of seen runs emits nothing", ev2 == [], f"{[e['kind'] for e in ev2]}")

    # 4. completed-but-silent run is an event of its own
    ev3, st = feed(mod, [run("r1"), run("r2"), run("r3"), run("r4", "completed", "")], st, 5_000)
    check("empty result -> task_run_empty",
          any(e["kind"] == "task_run_empty" for e in ev3), f"{[e['kind'] for e in ev3]}")

    # 5. a cancellation is the user's doing, not news
    ev4, st = feed(mod, [run("r1"), run("r5", "cancelled")], st, 6_000)
    check("cancelled run is not an anomaly event",
          [e for e in ev4 if e["kind"].startswith("task_run")] == [],
          f"{[e['kind'] for e in ev4]}")

    # 5b. a run that was queued behind an older run and then dropped is NOT a failure.
    # The platform reports it as `failed` with `[cancelled] [RUN_QUEUED] …`; waking the
    # supervisor at high priority for work that never ran and never lost is how a real
    # failure later gets read as noise (measured 2026-11-20 09:27, `--every 30m` behind
    # a run that took longer than 30 minutes).
    queued = "[cancelled] [RUN_QUEUED] run accepted and queued behind an older run"
    st7 = {}
    led7 = [run("q0")]
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(led7))
    mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0}, state=st7,
                now_ms=70_000, force=True, fetch=True)  # baseline
    led7.append(run("q1", "failed", "", err=queued))
    ev, st7 = mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0},
                          state=st7, now_ms=71_000, force=True, fetch=True)
    check("a queued-then-dropped run raises no task_run_failed",
          [e for e in ev if e["kind"] == "task_run_failed"] == [], f"{[e['kind'] for e in ev]}")
    check("a queued-then-dropped run is not counted as a run",
          st7["tasks"]["tsk_demo"]["runsSinceReview"] == 0,
          f"{st7['tasks']['tsk_demo']['runsSinceReview']}")
    check("a queued-then-dropped run does not start a failure streak",
          st7["tasks"]["tsk_demo"]["failureStreak"] == 0,
          f"{st7['tasks']['tsk_demo']['failureStreak']}")

    # 5c. …but a streak of them is the schedule being wrong, and says so once per
    # `task_starved_after` overlaps, at medium priority — never as a failure.
    got7 = []
    starved = []
    for i in range(2, 6):
        led7.append(run(f"q{i}", "failed", "", err=queued))
        ev, st7 = mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0,
                               "task_starved_after": 3},
                              state=st7, now_ms=71_000 + i * 1000, force=True, fetch=True)
        got7 += [e["kind"] for e in ev]
        starved += [e for e in ev if e["kind"] == "task_run_starved"]
    check("three overlaps in a row -> task_run_starved",
          got7.count("task_run_starved") == 1, f"{got7}")
    check("a starvation streak is medium, not high, and never a failure",
          "task_run_failed" not in got7
          and all(e["priority"] == "medium" for e in starved), f"{got7}")
    check("the starvation event names the trigger so the fix is visible",
          bool(starved) and starved[0]["detail"].get("trigger") == "every 60m",
          f"{starved and starved[0]['detail']}")
    check("fourth overlap does not emit the event again",
          got7.count("task_run_starved") == 1, f"{got7}")
    led7.append(run("q9"))
    ev, st7 = mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0,
                           "task_starved_after": 3},
                          state=st7, now_ms=80_000, force=True, fetch=True)
    check("one real run clears the overlap streak",
          st7["tasks"]["tsk_demo"]["overlapStreak"] == 0,
          f"{st7['tasks']['tsk_demo']['overlapStreak']}")
    # the guard must not swallow a genuine failure: same ledger, one real 502
    led7.append(run("q10", "failed", "", err="502 Bad Gateway"))
    ev, st7 = mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0,
                           "task_starved_after": 3},
                          state=st7, now_ms=81_000, force=True, fetch=True)
    check("a real failure right after an overlap streak still wakes at high priority",
          [(e["kind"], e["priority"]) for e in ev if e["kind"] == "task_run_failed"]
          == [("task_run_failed", "high")], f"{[(e['kind'], e['priority']) for e in ev]}")

    # 5e. a 5-second task must not wake the supervisor once per failed run.
    # Measured 2026-12-02 11:06–11:07: the `life-journal-server` on localhost:9527 was
    # down for ~2 minutes, `mesh-deliver` (every 5s) produced 12 `task_run_failed`
    # events for the same `Connection refused`, and each high event woke this session
    # for a whole run. First failure reports; repeats of the same kind for the same
    # task are folded until the cooldown expires, and the next one says how many.
    stC = {}
    ledC = [run("c0")]
    mod.fetch_tasks = lambda _cfg: ([T], "")
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(ledC))
    cfgC = {"task_review_every_runs": 6, "task_poll_seconds": 0,
            "task_anomaly_cooldown_minutes": 30}
    mod.collect(cfgC, state=stC, now_ms=100_000, force=True, fetch=True)  # baseline
    ledC.append(run("c1", "failed", "", err="Connection refused"))
    ev, stC = mod.collect(cfgC, state=stC, now_ms=105_000, force=True, fetch=True)
    check("first failure still reports immediately",
          [e["kind"] for e in ev if e["kind"] == "task_run_failed"] == ["task_run_failed"],
          f"{[e['kind'] for e in ev]}")
    folded = 0
    for i in range(2, 6):  # four more failures, 5 s apart — same outage
        ledC.append(run(f"c{i}", "failed", "", err="Connection refused"))
        ev, stC = mod.collect(cfgC, state=stC, now_ms=105_000 + i * 5_000,
                              force=True, fetch=True)
        folded += sum(1 for e in ev if e["kind"] == "task_run_failed")
    check("four repeats inside the cooldown raise no event at all", folded == 0, f"{folded}")
    check("the folded repeats are counted, not forgotten",
          stC["tasks"]["tsk_demo"]["anomalySuppressed"]["task_run_failed"] == 4,
          f"{stC['tasks']['tsk_demo'].get('anomalySuppressed')}")
    check("a still-failing task keeps its failure streak for the review trigger",
          stC["tasks"]["tsk_demo"]["failureStreak"] == 5,
          f"{stC['tasks']['tsk_demo']['failureStreak']}")
    ledC.append(run("c9", "failed", "", err="Connection refused"))
    open_ms = 105_000 + 30 * 60_000 + 1_000
    ev, stC = mod.collect(cfgC, state=stC, now_ms=open_ms, force=True, fetch=True)
    fails = [e for e in ev if e["kind"] == "task_run_failed"]
    check("after the cooldown the failure reports again", len(fails) == 1, f"{len(fails)}")
    check("that event says how many it folded",
          bool(fails) and fails[0]["detail"].get("foldedRepeats") == 4
          and "合并" in fails[0]["summary"], f"{fails and fails[0]['summary']}")
    check("the folded counter is cleared once reported",
          stC["tasks"]["tsk_demo"]["anomalySuppressed"]["task_run_failed"] == 0,
          f"{stC['tasks']['tsk_demo'].get('anomalySuppressed')}")
    ev2, _ = mod.collect(cfgC, state=stC, now_ms=open_ms + 5_000, force=True, fetch=True)
    check("re-polling the run that reported it emits nothing",
          [e for e in ev2 if e["kind"] == "task_run_failed"] == [],
          f"{[e['kind'] for e in ev2]}")

    # 5f. the gate must be the cooldown, not something that also hides real news:
    # with the cooldown off, the same two failures are two events.
    stD = {}
    ledD = [run("d0")]
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(ledD))
    cfgD = {"task_review_every_runs": 6, "task_poll_seconds": 0,
            "task_anomaly_cooldown_minutes": 0}
    mod.collect(cfgD, state=stD, now_ms=100_000, force=True, fetch=True)
    got = 0
    for i in range(1, 3):
        ledD.append(run(f"d{i}", "failed", "", err="502"))
        ev, stD = mod.collect(cfgD, state=stD, now_ms=100_000 + i * 5_000,
                              force=True, fetch=True)
        got += sum(1 for e in ev if e["kind"] == "task_run_failed")
    check("cooldown 0 disables the folding (two failures -> two events)", got == 2, f"{got}")

    # 5g. folding is per kind: a failure must not swallow a silent-success report.
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(ledC))
    ev, stC = mod.collect(cfgC, state=stC, now_ms=open_ms + 6_000, force=True, fetch=True)
    ledC.append(run("c10", "completed", ""))
    ev, stC = mod.collect(cfgC, state=stC, now_ms=open_ms + 7_000, force=True, fetch=True)
    check("a different kind is not folded behind task_run_failed",
          [e["kind"] for e in ev if e["kind"] == "task_run_empty"] == ["task_run_empty"],
          f"{[e['kind'] for e in ev]}")

    # 5h. A failure the *next fire* already disproved is not news — but only for a
    # schedule tight enough for the next fire to be seconds away. Measured 2026-12-03:
    # `mesh-deliver` (`every 5s`) logged `Connection refused (os error 61)` at 10:14:42,
    # 11:12:22, 11:28:17 and 12:31:02 — exactly the four `life-journal-server`
    # restarts — and the run 5 s later was `completed` every time. Four high wake-ups,
    # one whole supervisor run each, for an outage that healed itself between fires.
    import json as _json
    FAST = {"id": "tsk_fast", "name": "5 秒投递", "enabled": True, "trigger": "every 5s"}
    SLOW = dict(FAST, id="tsk_slow", trigger="every 60m")
    DAILY = dict(FAST, id="tsk_daily", trigger="daily 08:00")
    cfgT = {"task_review_every_runs": 6, "task_poll_seconds": 0,
            "task_transient_failure_max_interval_seconds": 60}
    BASE = 1_800_000_000_000

    def transient_case(task, ledger, base_n=1):
        stT = {}
        mod.fetch_tasks = lambda _cfg: ([task], "")
        mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(ledger[:base_n]))
        mod.collect(cfgT, state=stT, now_ms=BASE - 60_000, force=True, fetch=True)  # baseline
        mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(ledger))
        ev, stT = mod.collect(cfgT, state=stT, now_ms=BASE + 60_000, force=True, fetch=True)
        return ([e["kind"] for e in ev if e["kind"] == "task_run_failed"], stT)

    led_blip = [run("h0", started=BASE),
                run("h1", "failed", "", err="Connection refused (os error 61)", started=BASE + 5_000),
                run("h2", "completed", "ok", started=BASE + 10_000)]
    got, stT = transient_case(FAST, led_blip)
    check("5s task: failure then success 5 s later -> no wake-up", got == [], f"{got}")
    check("the suppressed failure is still counted in the state record",
          stT["tasks"]["tsk_fast"].get("transientFailures") == 1,
          f"{stT['tasks']['tsk_fast']}")
    # …and it is still in the digest, which is where a review looks.
    digT = pathlib.Path(tempfile.mkdtemp(prefix="digest-")) / "fast.md"
    mod.future = lambda _cfg, _args, timeout=30: (
        0, _json.dumps({"task": dict(FAST, prompt="x" * 10, promptVersion=1)}), "")
    mod.digest("tsk_fast", cfgT, task=FAST, runs=list(reversed(led_blip)), state=stT,
               out=str(digT), say=lambda _s: None)
    bodyT = digT.read_text(encoding="utf-8")
    check("a suppressed transient failure still shows up in the digest",
          "异常" in bodyT and "Connection refused" in bodyT, bodyT[:200])

    got, _ = transient_case(SLOW, [run("i0", started=BASE),
                                   run("i1", "failed", "", err="502", started=BASE + 5_000),
                                   run("i2", "completed", "ok", started=BASE + 10_000)])
    check("60m task: same shape still wakes (interval above the cap)",
          got == ["task_run_failed"], f"{got}")
    got, _ = transient_case(dict(FAST, id="tsk_90s", trigger="every 90s"),
                            [run("l0", started=BASE),
                             run("l1", "failed", "", err="502", started=BASE + 5_000),
                             run("l2", "completed", "ok", started=BASE + 10_000)])
    check("every 90s is above the 60 s cap -> still wakes", got == ["task_run_failed"], f"{got}")
    got, _ = transient_case(DAILY, [run("m0", started=BASE),
                                    run("m1", "failed", "", err="502", started=BASE + 5_000),
                                    run("m2", "completed", "ok", started=BASE + 10_000)])
    check("a trigger with no readable interval (daily 08:00) still wakes",
          got == ["task_run_failed"], f"{got}")
    got, _ = transient_case(FAST, [run("n0", started=BASE),
                                   run("n1", "failed", "", err="502", started=BASE + 5_000),
                                   run("n2", "failed", "", err="502", started=BASE + 10_000)])
    check("two failures in a row still wake (a streak is not a blip)",
          got == ["task_run_failed", "task_run_failed"], f"{got}")
    got, _ = transient_case(FAST, [run("o0", started=BASE),
                                   run("o1", "failed", "", err="502", started=BASE + 5_000),
                                   run("o2", "running", "", started=BASE + 10_000)])
    check("a later run still in flight is not proof of success",
          got == ["task_run_failed"], f"{got}")
    got, _ = transient_case(FAST, [run("p0", started=BASE),
                                   run("p1", "failed", "", err="502", started=None)])
    check("a failure with no startedAt cannot be ordered -> still wakes",
          got == ["task_run_failed"], f"{got}")
    got, _ = transient_case(FAST, [run("q0", started=BASE),
                                   run("q1", "completed", "ok", started=BASE + 5_000),
                                   run("q2", "failed", "", err="502", started=BASE + 10_000)])
    check("an earlier completed run is not mistaken for a later one",
          got == ["task_run_failed"], f"{got}")
    # 0 = off: the same blip reports again.
    cfgOff = dict(cfgT, task_transient_failure_max_interval_seconds=0)
    stOff = {}
    ledOff = [run("r10", started=BASE)]
    mod.fetch_tasks = lambda _cfg: ([FAST], "")
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(ledOff))
    mod.collect(cfgOff, state=stOff, now_ms=BASE - 60_000, force=True, fetch=True)
    ledOff += [run("r11", "failed", "", err="502", started=BASE + 5_000),
               run("r12", "completed", "ok", started=BASE + 10_000)]
    ev, stOff = mod.collect(cfgOff, state=stOff, now_ms=BASE + 60_000, force=True, fetch=True)
    check("0 disables the rule (the blip reports again)",
          [e["kind"] for e in ev if e["kind"] == "task_run_failed"] == ["task_run_failed"],
          f"{[e['kind'] for e in ev]}")
    # the interval reader itself: only `every <N><unit>` is readable
    check("trigger `every 5s` reads as 5 s", mod.trigger_interval_seconds("every 5s") == 5)
    check("trigger `every 30m` reads as 1800 s", mod.trigger_interval_seconds("every 30m") == 1800)
    check("trigger `daily 08:00` is not readable",
          mod.trigger_interval_seconds("daily 08:00") is None)
    check("a missing trigger is not readable", mod.trigger_interval_seconds(None) is None)

    # 6. the review is asked for by itself after `every` runs, exactly once
    st2 = {}
    mod.fetch_tasks = lambda _cfg: ([T], "")
    ledger = [run("a1")]
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(ledger))
    mod.collect({"task_review_every_runs": 2, "task_poll_seconds": 0}, state=st2,
                now_ms=10_000, force=True, fetch=True)  # baseline
    for i in range(2, 5):
        ledger.append(run(f"a{i}"))
        ev, st2 = mod.collect({"task_review_every_runs": 2, "task_poll_seconds": 0},
                              state=st2, now_ms=10_000 + i * 1000, force=True, fetch=True)
        ev = [e for e in ev if e["kind"] == "task_review"]
        if i == 3:
            check("review fires once the threshold is reached", len(ev) == 1, f"{ev}")
            check("review names the run count and the task",
                  ev and "2 次运行未复盘" in ev[0]["summary"], f"{ev and ev[0]['summary']}")
        if i == 4:
            check("review is not re-asked every poll", ev == [], f"{[e['summary'] for e in ev]}")
    check("reviewPending is set until reviewed", st2["tasks"]["tsk_demo"]["reviewPending"])

    # 7. reviewing closes the loop and lets a later batch ask again
    mod.mark_reviewed("tsk_demo", state=st2, now_ms=20_000)
    check("reviewed resets the counter", st2["tasks"]["tsk_demo"]["runsSinceReview"] == 0)
    check("reviewed clears pending", st2["tasks"]["tsk_demo"]["reviewPending"] is False)
    for i in range(5, 8):
        ledger.append(run(f"a{i}"))
        ev, st2 = mod.collect({"task_review_every_runs": 2, "task_poll_seconds": 0},
                              state=st2, now_ms=20_000 + i * 1000, force=True, fetch=True)
        ev = [e for e in ev if e["kind"] == "task_review"]
        if i == 6:
            check("next batch asks again", len(ev) == 1, f"{ev}")

    # 8. two consecutive failures ask for a review even below the run threshold
    st3 = {}
    led3 = [run("b1")]
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(led3))
    mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0}, state=st3,
                now_ms=30_000, force=True, fetch=True)
    got = []
    for i, status in ((2, "failed"), (3, "failed")):
        led3.append(run(f"b{i}", status, "", err="502"))
        ev, st3 = mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0},
                              state=st3, now_ms=30_000 + i * 1000, force=True, fetch=True)
        got += [e["kind"] for e in ev]
    check("two failures in a row -> review", "task_review" in got, f"{got}")

    # 8b. the run-count review is throttled by a floor, because `every` counts runs and
    # its wall-clock meaning depends on the trigger: six runs of a daily task is six days,
    # six runs of an hourly task is six hours. Without the floor an hourly task is reviewed
    # four times a day over the same unchanged ledger.
    st5 = {}
    led5 = [run("e1")]
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(led5))
    cfg_floor = {"task_review_every_runs": 2, "task_poll_seconds": 0, "task_review_min_hours": 12}
    mod.collect(cfg_floor, state=st5, now_ms=50_000, force=True, fetch=True)  # baseline
    led5 += [run("e2"), run("e3")]
    six_h = 6 * 3600_000
    ev, st5 = mod.collect(cfg_floor, state=st5, now_ms=50_000 + six_h, force=True, fetch=True)
    check("floor: threshold reached but reviewed recently -> no review",
          [e for e in ev if e["kind"] == "task_review"] == [],
          f"{[e['kind'] for e in ev]}")
    check("floor: the debt is still counted while throttled",
          st5["tasks"]["tsk_demo"]["runsSinceReview"] == 2,
          f"{st5['tasks']['tsk_demo']['runsSinceReview']}")
    ev, st5 = mod.collect(cfg_floor, state=st5, now_ms=50_000 + 13 * 3600_000,
                          force=True, fetch=True)
    check("floor: past the floor the review fires",
          len([e for e in ev if e["kind"] == "task_review"]) == 1, f"{[e['kind'] for e in ev]}")

    # 8c. a failure streak ignores the floor: two failures in a row are worth saying now
    st6 = {}
    led6 = [run("f1")]
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(led6))
    mod.collect(cfg_floor, state=st6, now_ms=60_000, force=True, fetch=True)  # baseline
    led6 += [run("f2", "failed", "", err="502"), run("f3", "failed", "", err="502")]
    ev, st6 = mod.collect(cfg_floor, state=st6, now_ms=60_000 + 600_000, force=True, fetch=True)
    check("floor does not silence a failure streak",
          "task_review" in [e["kind"] for e in ev], f"{[e['kind'] for e in ev]}")

    # 8d. a command task's review must ride the heartbeat (low) instead of waking the
    # session. PR #554 branched on the list row's `action`/`command`, but
    # `future task list --json` carries neither (measured 2026-12-04: keys are
    # id/name/enabled/trigger/nextDueAt/queued/…), so that branch was always False:
    # mesh-deliver's review kept arriving at `medium` and woke a whole run to read 724
    # identical green rounds. The priority must come from `task show`, and an
    # unreadable answer must fall back to medium rather than silence a stalled task.
    CMD = {"id": "tsk_cmd", "name": "投递", "enabled": True, "trigger": "every 60s"}
    cfg8 = {"task_review_every_runs": 2, "task_poll_seconds": 0}
    _fetch_tasks_before = mod.fetch_tasks   # section 9 resolves a real task by name

    def review_priority(task, show, ledger_extra=()):
        mod.fetch_tasks = lambda _cfg: ([task], "")
        led = [run("g1")]
        mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(led))
        mod.future = show
        st = {}
        mod.collect(cfg8, state=st, now_ms=90_000, force=True, fetch=True)  # baseline
        led += list(ledger_extra) or [run("g2"), run("g3")]
        ev, _ = mod.collect(cfg8, state=st, now_ms=91_000, force=True, fetch=True)
        return [(e["priority"], e["summary"]) for e in ev if e["kind"] == "task_review"]

    def says(payload, rc=0):
        return lambda _cfg, _args, timeout=30: (
            rc, _json.dumps(payload) if rc == 0 else "", "" if rc == 0 else "boom")

    got8 = review_priority(CMD, says({"action": "command", "command": "true"}))
    check("a green command task's review is low priority",
          [p for p, _ in got8] == ["low"], f"{got8}")
    got8b = review_priority(CMD, says({"task": {"action": "command", "command": "true"}}))
    check("`task show` wrapped in {task: ...} is read too",
          [p for p, _ in got8b] == ["low"], f"{got8b}")
    got8c = review_priority(dict(CMD, id="tsk_prompt"), says({"action": "prompt", "prompt": "x"}))
    check("a prompt task's review stays medium",
          [p for p, _ in got8c] == ["medium"], f"{got8c}")
    got8d = review_priority(CMD, says({}, rc=1))
    check("an unreadable task show keeps medium (never silences a stalled task)",
          [p for p, _ in got8d] == ["medium"], f"{got8d}")
    # …and the fail count must say which window it counted: 724 unreviewed runs are
    # summarised from at most 30 fetched ones.
    got8e = review_priority(CMD, says({"action": "command"}))
    check("a green command review carries no failure note",
          got8e and "失败" not in got8e[0][1], f"{got8e}")
    # A window with a failed run keeps medium — then the review has an action in it.
    got8f = review_priority(CMD, says({"action": "command"}),
                            [run("g2"), run("g3", "failed", err="502")])
    check("a command review covering a failure stays medium",
          [p for p, _ in got8f] == ["medium"], f"{got8f}")
    mod.fetch_tasks = _fetch_tasks_before  # don't leak the stub into section 9

    # 9. digest: one file to read instead of N runs, with the repetition analysis
    import json as _json
    # 8d leaves `mod.future` returning `{"action": "command"}` for a task whose id is
    # not `tsk_demo`; the digest of a *prompt* task must not inherit that stub, or
    # every later section of this test reads the command-task branch by accident.
    mod.future = lambda _cfg, _args, timeout=30: (
        0, _json.dumps({"task": dict(T, action="prompt", prompt="x" * 100,
                                     promptVersion=7)}), "")
    mod.fetch_runs = lambda _cfg, _tid, limit=20: [
        run("d1", text="本轮结论：A 已完成\n仍不确定：X 这条链路在真机上没有验证过\n跳过: fix/foo 分支有未落地内容"),
        run("d2", text="本轮结论：A 已完成\n仍不确定：X 这条链路在真机上没有验证过\n跳过: fix/foo 分支有未落地内容"),
        run("d3", text="本轮结论：A 已完成\n仍不确定：X 这条链路在真机上没有验证过\n跳过: fix/foo 分支有未落地内容")]
    path = mod.digest("tsk_demo", {"task_review_every_runs": 3}, runs_n=3)
    body = pathlib.Path(path).read_text(encoding="utf-8")
    check("digest is written to the state dir", pathlib.Path(path).exists() and "Digest" not in body)
    check("digest states the prompt version and size", "v7" in body and "100 字符" in body)
    check("digest counts the repeated uncertain line", "仍不确定" in body and "×3" in body)
    check("digest ends with the three review questions", "复盘要回答的三件事" in body)

    # 9b. a **command** task's digest must not carry the prompt-task sections. Its
    # ledger row is the command plus `exit N · Tt`, so the 「版本」 column is always
    # `vNone`, 「每轮都出现的行」 is the command echoed back N times, 「各轮自述」 is
    # N copies of one line, and the closing question 「要不要改提示词」 has no object.
    # Measured: the `mesh-deliver` review (every 60s, action `command`) handed out a
    # 200-line digest in which every section said "the same green round".
    CMD2 = {"id": "tsk_cmd2", "name": "投递", "enabled": True, "trigger": "every 60s",
            "sessionRetention": "keep",
            "action": "command",
            "command": "HOME='<home>' agent-mesh deliver --wait 55 --cooldown 5"}
    mod.fetch_tasks = lambda _cfg: ([CMD2], "")
    mod.future = lambda _cfg, _args, timeout=30: (
        0, _json.dumps({"task": CMD2}), "")
    mod.fetch_runs = lambda _cfg, _tid, limit=20: [
        run("m1", text="$ agent-mesh deliver --wait 55 --cooldown 5\nexit 0 · 54.3s"),
        run("m2", text="$ agent-mesh deliver --wait 55 --cooldown 5\nexit 0 · 54.2s"),
        run("m3", text="$ agent-mesh deliver --wait 55 --cooldown 5\nexit 0 · 54.1s")]
    path2 = mod.digest("tsk_cmd2", {"task_review_every_runs": 3}, runs_n=3)
    body2 = pathlib.Path(path2).read_text(encoding="utf-8")
    check("a command digest says it has no prompt to rewrite",
          "命令任务" in body2 and "没有提示词可改" in body2, body2[:120])
    check("a command digest still prints the command under review",
          "agent-mesh deliver" in body2, body2[:200])
    check("a command digest drops the always-vNone 版本 column",
          "| 版本 |" not in body2 and "| started | status | 用时 |" in body2,
          [ln for ln in body2.splitlines() if ln.startswith("| #")][:2])
    check("a command digest drops the repeated-line section (it is the command)",
          "每轮都出现的行" not in body2, body2[:300])
    check("a command digest prints one round, not N copies",
          body2.count("exit 0 · 54.") == 1
          and "其余 2 轮逐字相同" in body2,
          body2.count("exit 0 · 54."))
    check("a command digest asks the two questions it can answer",
          "复盘要回答的两件事" in body2 and "exit 0" in body2
          and "复盘要回答的三件事" not in body2, body2[-400:])
    # …and a *changed* round must still surface: the anomaly section is the place.
    mod.fetch_runs = lambda _cfg, _tid, limit=20: [
        run("m1", text="$ agent-mesh deliver --wait 55 --cooldown 5\nexit 0 · 54.3s"),
        run("m2", "failed", "Connection refused", err="Connection refused"),
        run("m3", text="$ agent-mesh deliver --wait 55 --cooldown 5\nexit 0 · 54.1s")]
    path3 = mod.digest("tsk_cmd2", {"task_review_every_runs": 3}, runs_n=3)
    body3 = pathlib.Path(path3).read_text(encoding="utf-8")
    check("a changed round in a command digest still shows in 异常",
          "## 异常" in body3 and "Connection refused" in body3, body3[:400])
    mod.fetch_tasks = _fetch_tasks_before
    rep = mod.repeated_lines(["alpha beta gamma delta\none two three four five",
                              "alpha beta gamma delta\nsix seven eight nine ten",
                              "alpha beta gamma delta\n" + "x" * 30])
    check("repeated lines are counted across runs",
          any("alpha beta gamma delta" in ln for _, ln in rep), f"{rep}")

    # 10. ids are stable, so a lost state file cannot duplicate an event
    check("event ids are deterministic",
          mod.event_id("task_run_failed", "trn_abc-1") == mod.event_id("task_run_failed", "trn_abc-1"))
    check("event ids differ per run",
          mod.event_id("task_run_failed", "trn_a") != mod.event_id("task_run_failed", "trn_b"))

    # 10b. an in-flight run is not a fact yet: it must not be counted toward a
    # review, and above all must not be remembered as seen — otherwise a failure
    # that arrives minutes later can never be reported (the whole point).
    st4 = {}
    led4 = [run("c1")]
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(led4))
    mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0}, state=st4,
                now_ms=40_000, force=True, fetch=True)  # baseline
    led4.append(run("c2", "running", ""))
    ev5, st4 = mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0},
                           state=st4, now_ms=41_000, force=True, fetch=True)
    check("an in-flight run is not counted", st4["tasks"]["tsk_demo"]["runsSinceReview"] == 0,
          f"{st4['tasks']['tsk_demo']['runsSinceReview']}")
    check("an in-flight run is not marked seen",
          "c2" not in st4["tasks"]["tsk_demo"]["seenRunIds"], f"{st4['tasks']['tsk_demo']['seenRunIds']}")
    check("an in-flight run is not an event", ev5 == [], f"{[e['kind'] for e in ev5]}")
    led4[-1] = run("c2", "failed", "", err="502 after the fact")
    ev6, st4 = mod.collect({"task_review_every_runs": 6, "task_poll_seconds": 0},
                           state=st4, now_ms=42_000, force=True, fetch=True)
    check("the same run reported once it settles",
          [e["kind"] for e in ev6] == ["task_run_failed"], f"{[e['kind'] for e in ev6]}")

    # 11. the wiring: events only matter if the scanner actually asks for them and
    # puts them in the same list it writes to inbox/pending.jsonl, and if the wake
    # gate treats a medium event as notify-worthy (it does: NOTIFY_PRIORITY).
    scan_src = (ROOT / "bin" / "scan.py").read_text(encoding="utf-8")
    check("scan polls the ledger", "taskruns.collect(" in scan_src)
    check("scan appends those events", "for ev in task_events" in scan_src and "events.append(ev)" in scan_src)
    check("scan reports them in health", "\"taskEvents\"" in scan_src)
    decide_src = (ROOT / "bin" / "decide.py").read_text(encoding="utf-8")
    check("a medium task event can wake a turn", '"medium"' in decide_src.split("NOTIFY_PRIORITY", 1)[1][:80])

    # 12. `reviewed` must refuse an unknown target instead of inventing one. The
    # CLI used to fall back to the raw argument, so a truncated id (I passed an
    # event id's tail once) created a task record of its own: it printed
    # "counter reset" while the real task stayed at six unreviewed runs and asked
    # again an hour later. Refusing costs a retry; a false success costs a whole
    # extra review cycle.
    st5 = {"tasks": {"tsk_demo": {"runsSinceReview": 6, "reviewPending": True}}}
    tasks5 = [{"id": "tsk_demo", "name": "演示任务"}]
    said: list[str] = []
    rc_bad = mod.cmd_reviewed(["tsk_demoXXXX"], {"task_review_every_runs": 6},
                              state=st5, tasks=tasks5, say=said.append)
    check("reviewed refuses an unknown target", rc_bad == 1, f"rc={rc_bad}")
    check("an unknown target creates no task record",
          list(st5["tasks"]) == ["tsk_demo"], f"{list(st5['tasks'])}")
    check("the refusal still leaves the real counter alone",
          st5["tasks"]["tsk_demo"]["runsSinceReview"] == 6,
          f"{st5['tasks']['tsk_demo']['runsSinceReview']}")
    check("the refusal names the known tasks", "tsk_demo" in (said[-1] if said else ""),
          f"{said[-1:]}")
    rc_ok = mod.cmd_reviewed(["tsk_demo"], {"task_review_every_runs": 6},
                             state=st5, tasks=tasks5, say=said.append)
    check("reviewed resets a real task", rc_ok == 0 and
          st5["tasks"]["tsk_demo"]["runsSinceReview"] == 0,
          f"rc={rc_ok} n={st5['tasks']['tsk_demo']['runsSinceReview']}")
    rc_name = mod.cmd_reviewed(["演示任务"], {"task_review_every_runs": 6},
                               state=st5, tasks=tasks5, say=said.append)
    check("reviewed accepts the task name too", rc_name == 0, f"rc={rc_name}")

    # 12b. Every id on the line is reviewed. On 2026-11-21 I passed eight ids in one
    # call, got a single "counter reset" line, and seven tasks stayed unreviewed —
    # the same silent partial success as above, one level up: the command printed
    # success and the ledger disagreed. A bad id in the middle must not swallow the
    # ids after it, and the exit code must say something went wrong.
    st6 = {"tasks": {"tsk_a": {"runsSinceReview": 3, "reviewPending": True},
                     "tsk_b": {"runsSinceReview": 3, "reviewPending": True}}}
    tasks6 = [{"id": "tsk_a", "name": "甲"}, {"id": "tsk_b", "name": "乙"}]
    said6: list[str] = []
    rc_many = mod.cmd_reviewed(["tsk_a", "tsk_nope", "tsk_b"],
                               {"task_review_every_runs": 6},
                               state=st6, tasks=tasks6, say=said6.append)
    check("reviewed handles every id on the line",
          st6["tasks"]["tsk_a"]["runsSinceReview"] == 0
          and st6["tasks"]["tsk_b"]["runsSinceReview"] == 0,
          f"a={st6['tasks']['tsk_a']['runsSinceReview']} b={st6['tasks']['tsk_b']['runsSinceReview']}")
    check("an unknown id in the middle still fails the command", rc_many == 1, f"rc={rc_many}")
    check("both resets are reported", sum("counter reset" in s for s in said6) == 2,
          f"{said6}")

    # 13. the digest an event hands out must be current, and the summary must say
    # why the review is due. Both were wrong in the same way: they reported the
    # *previous* review's leftovers. Six stale events once pointed at digests that
    # were 24h old (the runs already reviewed), and every staleness prompt read
    # "已有 1 次运行未复盘" — a wording that looks like a broken counter.
    mod.future = lambda _cfg, _args, timeout=30: (
        0, _json.dumps({"task": dict(T, action="prompt", prompt="x" * 100,
                                     promptVersion=9)}), "")
    st7 = {}
    led7 = [run("e1")]
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(led7))
    mod.collect({"task_review_every_runs": 2, "task_poll_seconds": 0}, state=st7,
                now_ms=50_000, force=True, fetch=True)  # baseline
    stale_digest = pathlib.Path(mod.DIGEST_DIR) / "tsk_demo.md"
    stale_digest.parent.mkdir(parents=True, exist_ok=True)
    stale_digest.write_text("# STALE — last review's digest\n", encoding="utf-8")
    led7 += [run("e2"), run("e3")]
    ev7, st7 = mod.collect({"task_review_every_runs": 2, "task_poll_seconds": 0},
                           state=st7, now_ms=51_000, force=True, fetch=True)
    rev7 = [e for e in ev7 if e["kind"] == "task_review"]
    body7 = stale_digest.read_text(encoding="utf-8") if stale_digest.exists() else ""
    check("an emitted review rewrites the digest it points at",
          "STALE" not in body7 and "定时任务复盘" in body7, f"{body7[:60]!r}")
    check("the rewritten digest reflects the current prompt version", "v9" in body7,
          f"{body7[:200]!r}")
    check("the event points at the digest that was just written",
          rev7 and rev7[0]["detail"].get("digest") == str(stale_digest),
          f"{rev7 and rev7[0]['detail'].get('digest')}")

    # 13b. a staleness prompt names the hours, not a bare run count
    st8 = {"tasks": {"tsk_demo": {"name": "演示任务", "seenRunIds": ["f1"],
                                  "runsSinceReview": 0,
                                  "lastReviewMs": 60_000 - 26 * 3600_000,
                                  "failureStreak": 0, "reviewPending": False,
                                  "reviewEmittedRuns": 0}}}
    led8 = [run("f1", ver=9), run("f2", ver=9)]
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(led8))
    ev8, st8 = mod.collect({"task_review_every_runs": 6, "task_review_max_hours": 24,
                            "task_poll_seconds": 0}, state=st8, now_ms=60_000,
                           force=True, fetch=True)
    rev8 = [e for e in ev8 if e["kind"] == "task_review"]
    check("a stale review says how long it has been", rev8 and "小时未复盘" in rev8[0]["summary"],
          f"{rev8 and rev8[0]['summary']}")
    check("a stale review does not pretend six runs piled up",
          rev8 and "6 次运行" not in rev8[0]["summary"], f"{rev8 and rev8[0]['summary']}")
    check("the event carries the reason it is due",
          rev8 and "小时未复盘" in (rev8[0]["detail"].get("dueReason") or ""),
          f"{rev8 and rev8[0]['detail'].get('dueReason')}")

    # 11. `list` says which records are no longer real tasks. The ledger is append-only,
    # so a task the user deleted keeps its row; without this mark a review reads it as
    # live work (a deleted 3-hourly cleanup task sat in `list` for a day that way).
    import contextlib
    import io
    mod.save_json(str(mod.STATE_PATH), {"tasks": {
        "tsk_live": {"name": "活任务", "runsSinceReview": 0, "failureStreak": 0,
                     "reviewPending": False},
        "tsk_gone": {"name": "已删任务", "runsSinceReview": 3, "failureStreak": 0,
                     "reviewPending": False}}})
    mod.fetch_tasks = lambda _cfg: ([{"id": "tsk_live", "name": "活任务"}], "")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mod.main(["list"])
    out = buf.getvalue()
    check("list marks a record whose task is gone", "已删任务" in out and "已删除" in out, out)
    check("list does not mark a live task as deleted",
          not any("已删除" in ln for ln in out.splitlines() if "活任务" in ln), out)

    def _boom(_cfg):
        raise RuntimeError("cli unavailable")

    mod.fetch_tasks = _boom
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mod.main(["list"])
    out = buf.getvalue()
    check("list says so when the live task list cannot be read",
          "活任务名单取不到" in out and "cli unavailable" in out, out)

    # 14. The id on the card must be a usable command argument. `inbox.py list` prints the
    # event id, and that is what the documented loop hands back to `digest` / `reviewed`.
    # The generic `event_id()` dropped the separator in `tsk_…` and glued the counters on,
    # so every copy-paste ended in `no task matching` — one task accumulated 27 unreviewed
    # runs that way, and the failure looked like nobody was doing the review.
    REAL = {"id": "tsk_6602174f54c14c55b122e520c718fe82", "name": "dev 分支 PR 合并",
            "enabled": True, "trigger": "every 60m", "sessionRetention": "delete"}
    mod.future = lambda _cfg, _args, timeout=30: (
        0, _json.dumps({"task": dict(REAL, prompt="x" * 100, promptVersion=3)}), "")
    st9 = {}
    led9 = [run("g1")]
    mod.fetch_tasks = lambda _cfg: ([REAL], "")
    mod.fetch_runs = lambda _cfg, _tid, limit=20: list(reversed(led9))
    mod.collect({"task_review_every_runs": 1, "task_poll_seconds": 0}, state=st9,
                now_ms=70_000_000, force=True, fetch=True)  # baseline
    led9.append(run("g2", ver=3))
    ev9, st9 = mod.collect({"task_review_every_runs": 1, "task_poll_seconds": 0},
                           state=st9, now_ms=70_000_000 + 3_600_000, force=True, fetch=True)
    rev9 = [e for e in ev9 if e["kind"] == "task_review"]
    check("a review event carries the real task id",
          rev9 and rev9[0]["detail"].get("task_id") == REAL["id"],
          f"{rev9 and rev9[0]['detail']}")
    check("the review event id keeps the id readable",
          rev9 and REAL["id"] in rev9[0]["id"], f"{rev9 and rev9[0]['id']}")

    task9, amb9 = mod.resolve_task([REAL], rev9[0]["id"] if rev9 else "")
    check("the event id resolves to that task",
          task9 is not None and task9["id"] == REAL["id"] and amb9 == [],
          f"{task9} {amb9}")
    legacy = "evt_task_review_tsk6602174f54c14c55b122e520c718fe8214985"
    task9b, amb9b = mod.resolve_task([REAL], legacy)
    check("a legacy event id (separators stripped, counters glued) still resolves",
          task9b is not None and task9b["id"] == REAL["id"], f"{task9b} {amb9b}")
    task9c, _ = mod.resolve_task([REAL], REAL["id"])
    check("the plain task id still resolves", task9c is not None and task9c["id"] == REAL["id"],
          f"{task9c}")

    st9["tasks"][REAL["id"]]["runsSinceReview"] = 3
    said9: list[str] = []
    rc9 = mod.cmd_reviewed([rev9[0]["id"]] if rev9 else ["nothing"],
                           {"task_review_every_runs": 1}, state=st9, tasks=[REAL],
                           say=said9.append)
    check("`reviewed <event id>` resets the counter",
          rc9 == 0 and st9["tasks"][REAL["id"]]["runsSinceReview"] == 0,
          f"rc={rc9} {said9[-1:]}")

    # ... and a prefix that matches two tasks is still refused, never guessed
    twins = [{"id": "tsk_aaaa1111aaaa1111aaaa1111aaaa1111", "name": "甲"},
             {"id": "tsk_aaaa2222aaaa2222aaaa2222aaaa2222", "name": "乙"}]
    got9, amb9c = mod.resolve_task(twins, "tsk_aaaa")
    check("a normalized prefix that matches two tasks is ambiguous",
          got9 is None and len(amb9c) == 2, f"{got9} {amb9c}")

    print(f"\n{'ALL OK' if not FAILS else str(len(FAILS)) + ' FAILED'}")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
