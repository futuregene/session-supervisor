#!/usr/bin/env python3
"""Watch scheduled-task runs, and make a review of them happen instead of a memory.

Why this exists (user, 2026-10-21: 「现在会话总管对那些已经执行完，并且执行完就
删除会话的定时任务，是不是没办法拿到结果进行反思」):

Most of this deployment's tasks run as `session retention = delete` — the run's
conversation is thrown away the moment it settles, so `bin/scan.py` (which reads
`future session list`) can never see them, and no event is ever produced for them.
Measured that day: 8 of 13 tasks delete their session, 9 of the 13 每小时 dev-PR
runs were already gone, and in 111 recorded runs `feedback` was **NULL in every
row** — the reflective hook existed and had never been used.

What survives is the task ledger (`task_runs`: status, error, prompt version, the
run's answer), so reflection is possible — it just has to be *triggered*. This
module turns that ledger into events, which the existing wake path already knows
how to act on:

  task_run_failed   high    a new run ended in a non-success state — except a
                            *transient* one: a short-interval task whose next run
                            already completed (see `followed_by_success`)
  task_run_starved  medium  the trigger fired while the previous run of the same task
                            was still going, so the run was queued and then dropped —
                            one overlap is noise, a streak means the interval is shorter
                            than the work
  task_run_empty    medium  a run "completed" without producing any answer
                            (measured twice on the hourly task at prompt v12/v13:
                            a silent no-op nobody noticed)
  task_review       medium  enough new runs have piled up since the last review
                            (default 6, i.e. ~6 h for an hourly task), or two
                            consecutive failures

`task_review` is the actual answer to the user's question: it fires on its own
after every N runs, so optimisation does not depend on the supervisor remembering
to look. `digest` then writes one compact file to read instead of N runs.

No model calls here; everything is the ledger plus a few `future task` reads.

  taskruns.py collect [--json] [--force]      # scan entry point: new events + state
  taskruns.py list [--json]                   # tasks with their run counters
  taskruns.py digest <task> [--runs N] [--out F] [--print]
  taskruns.py reviewed <task>...              # close the loop: reset the counters (all ids)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

WATCH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from toolpath import tool_path, config_path  # noqa: E402
import atomicio  # noqa: E402  (bin/ is on sys.path)

CFG_PATH = config_path()
STATE_PATH = os.path.join(WATCH, "state", "taskruns.json")
DIGEST_DIR = os.path.join(WATCH, "state", "task-digests")
# Mirrored into the SQLite store before the file write (see bin/scan.py). One hook
# here covers both callers (the 30 s scan and `taskruns.py` itself).
import store  # noqa: E402

# `completed` is the only success spelling the ledger uses; everything else is worth
# an event except a user cancellation, which is the user's own doing (the scan does not
# report cancelled runs either, see `REAL_FAILURES` in bin/scan.py).
FAIL_STATUSES = ("failed", "error", "aborted", "timeout", "crashed")
QUIET_STATUSES = ("cancelled",)

# A run that never executed still lands in `FAIL_STATUSES`: when a trigger fires while
# the previous run of the same task is still going, the platform queues it and then
# drops the queue entry, recording the outcome as `failed` with the message
# `[cancelled] [RUN_QUEUED] run accepted and queued behind an older run`
# (measured 2026-11-20 09:27 on 美股夜盘盯盘与迭代: `--every 30m` behind a run that took
# longer than 30 minutes, which woke the supervisor at high priority for work that was
# never done and never lost). The marker is the evidence, not the status spelling: a
# queued-then-dropped run says nothing about the task's health, and reporting it as a
# failure is the same class of mistake as a checker that cannot go red.
QUEUED_MARKERS = ("[run_queued]", "queued behind an older run")

# A run row is written when the run *starts* (`status = running`), and
# `future task runs` lists it right away (the query has no status filter). So a poll
# taken mid-run sees a row that has not finished yet — and if it were accepted as
# final, two things would go wrong: the run would be counted toward a review before
# its outcome existed, and its id would be remembered as "seen", so a failure
# arriving minutes later could never be reported. That is exactly the case this
# feature is for, and it was live for one hour (measured: the 01:16 hourly run was
# in flight from 01:16:10 to 01:30:35, polled every 120 s throughout).
UNFINISHED_STATUSES = ("running", "pending", "queued", "starting", "")

# Lines a run writes about itself that are *not* a result: what it could not verify,
# what it skipped, what it wants from the user. They are the raw material of a prompt
# fix, so `digest` counts them across runs rather than printing them once.
UNCERTAIN = re.compile(r"不确定|未确认|未验证|没能在|没能验|仍不|尚未|待办|需要你|需你决定|留给下一轮")
RISK = re.compile(r"跳过|风险|未动|没动|未落地|残留|没有判断")


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json(path, obj):
    store.mirror_at("taskruns", store.write_taskruns, path, "taskruns", obj)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = atomicio.unique_tmp(path)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def future(cfg, args, timeout=30):
    exe = cfg.get("future_bin") or "future"
    env = dict(os.environ)
    env["PATH"] = tool_path()
    try:
        p = subprocess.run([exe] + args, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, env=env)
        return p.returncode, p.stdout, p.stderr
    except Exception as exc:  # noqa: BLE001
        return 127, "", str(exc)


def fetch_tasks(cfg):
    rc, out, err = future(cfg, ["task", "list", "--json"])
    if rc != 0:
        return [], f"task list rc={rc}: {err.strip()[:160]}"
    try:
        rows = json.loads(out)
    except Exception as exc:  # noqa: BLE001
        return [], f"task list parse: {exc}"
    if isinstance(rows, dict):
        rows = rows.get("tasks") or []
    return rows, ""


def fetch_runs(cfg, task_id, limit=20):
    rc, out, _ = future(cfg, ["task", "runs", task_id, "--limit", str(limit), "--json"])
    if rc != 0:
        return []
    try:
        rows = json.loads(out)
    except Exception:  # noqa: BLE001
        return []
    if isinstance(rows, dict):
        rows = rows.get("runs") or []
    return rows  # newest first


def is_command_task(cfg, task):
    """Does this task run a shell command, or a prompt?

    `future task list --json` carries neither `action` nor `command` (measured
    2026-12-04: the row's keys are id/name/enabled/trigger/nextDueAt/queued/…), so
    branching on the list row is *always* False. PR #554 did exactly that, so its
    `low` priority never took effect: mesh-deliver's review kept arriving at
    `medium` and woke the session for 724 identical green rounds. Ask `task show`,
    which does report them.

    Only called when a review is already due (at most once per review window), and
    a failed lookup answers "not a command task" — i.e. it keeps the waking
    priority, which is the harmless direction to be wrong in.
    """
    if task.get("action") or task.get("command"):
        return (task.get("action") or "command") == "command"
    rc, out, _ = future(cfg, ["task", "show", task.get("id") or "", "--json"])
    if rc != 0:
        return False
    try:
        t = json.loads(out)
        t = t.get("task", t) if isinstance(t, dict) else t
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(t, dict):
        return False
    return (t.get("action") or "command") == "command"


def watched(cfg, tasks):
    """Which tasks to watch: never the disabled ones, then the allow-list if any.

    A disabled task cannot produce runs, so polling it is pure cost. An empty
    `task_watch` means "all enabled tasks" — the user asked about the phenomenon, not
    about one task, and a task added tomorrow should not need a config edit.
    """
    allow = set(cfg.get("task_watch") or [])
    out = []
    for t in tasks:
        if not t.get("enabled"):
            continue
        if allow and t.get("id") not in allow:
            continue
        out.append(t)
    return out


def run_text(run):
    return (run.get("resultSummary") or run.get("resultText") or "").strip()


def queued_overlap(run):
    """True when the run never executed: queued behind an older one, then dropped."""
    if (run.get("status") or "").lower() not in FAIL_STATUSES:
        return False
    err = (run.get("errorMessage") or "").lower()
    return any(m in err for m in QUEUED_MARKERS)


def anomalies(run):
    """Events one finished run is entitled to, independent of any threshold."""
    status = (run.get("status") or "").lower()
    out = []
    if queued_overlap(run):
        return out  # never ran — the streak rule in `collect` owns this case
    if status in FAIL_STATUSES:
        out.append(("task_run_failed", "high",
                    f"定时任务运行失败：{status}",
                    {"runId": run.get("id"), "status": status,
                     "error": (run.get("errorMessage") or "")[:400]}))
    elif status in QUIET_STATUSES:
        pass  # the user stopped it; not news
    elif status == "completed" and not run_text(run):
        out.append(("task_run_empty", "medium",
                    "定时任务“完成”了但没有任何输出",
                    {"runId": run.get("id"), "promptVersion": run.get("promptVersion")}))
    return out


# `every <N><unit>` is the only trigger form whose interval can be read off the
# string. Anything else (`daily 08:00`, `weekly mon 09:00`, `once …`, cron, a missing
# trigger) yields None, and None means "not a short schedule" — the conservative
# side, because guessing an interval wrong here swallows a real failure.
_EVERY_RE = re.compile(
    r"^\s*every\s+(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes"
    r"|h|hr|hrs|hour|hours|d|day|days)\b", re.I)
_UNIT_SECONDS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
}


def trigger_interval_seconds(trigger):
    """Seconds between two fires of an `every <N><unit>` trigger; None if unknown.

    `every 5s` -> 5, `every 30m` -> 1800, `daily 08:00` -> None. A compound form
    (`every 1h30m`) matches neither branch and also returns None: half an interval
    read is worse than no interval, since the caller uses it to decide whether a
    failure is allowed to go unreported.
    """
    m = _EVERY_RE.match(str(trigger or ""))
    if not m:
        return None
    n = int(m.group(1))
    unit = _UNIT_SECONDS.get(m.group(2).lower())
    if not n or unit is None:
        return None
    return n * unit


def followed_by_success(run, runs):
    """True when a *later* run of the same task completed: the failure was a blip.

    Measured 2026-12-03: `mesh-deliver` (`every 5s`, `life-mesh deliver`) recorded a
    `Connection refused (os error 61)` at 10:14:42, 11:12:22, 11:28:17 and 12:31:02 —
    exactly the four times `life-journal-server` restarted — and the run 5 s later was
    `completed` every time. Four high-priority wake-ups, one whole run each, for a
    service restart that healed itself between two fires.

    Ordering is by `startedAt`, never by list position: the poll returns runs
    newest-first but an in-flight row sits in that same list, and a run without a
    timestamp cannot be placed at all. Both unknowns answer False (= report it),
    because the cost of reporting a blip is one wake-up and the cost of hiding an
    outage is that nobody looks.
    """
    started = run.get("startedAt")
    if not started:
        return False
    for other in runs or []:
        if other.get("id") == run.get("id"):
            continue
        o_started = other.get("startedAt")
        if not o_started or int(o_started) <= int(started):
            continue
        if (other.get("status") or "").lower() == "completed":
            return True
    return False


def event_id(kind, key):
    # Deterministic, so a re-poll cannot produce a second event for the same fact
    # even if the state file were lost: the inbox dedups on id as well.
    return f"evt_{kind}_{re.sub(r'[^A-Za-z0-9]+', '', str(key))[:40]}"


TASK_REVIEW_PREFIX = "evt_task_review_"


def task_review_event_id(task_id, runs_since, now_ms):
    """A `task_review` id that is *also* a usable task reference.

    `event_id()` removes every non-alphanumeric character, so `tsk_…` arrived as
    `tsk…` and the run/hour counters were glued straight onto the id. The id printed by
    `inbox.py list` is the handle a reader copies, so the documented loop
    (`digest <id>` / `reviewed <id>`) failed 100% of the time with `no task matching` —
    one task's 27 unreviewed runs were not a discipline problem but a broken command
    (2026-11). Keep the separators, keep the counters there for uniqueness; both are
    undone by `normalize_ref()`.
    """
    safe = re.sub(r"[^0-9A-Za-z_]", "", str(task_id))
    return f"{TASK_REVIEW_PREFIX}{safe}_{int(runs_since)}_{int(now_ms // 3600_000)}"


def collect(cfg=None, state=None, now_ms=None, force=False, fetch=True):
    """Poll the watched tasks; return (events, state). Pure unless `fetch` is False.

    Idempotent by run id: a run already in `seenRunIds` never produces a second
    event, so the 30-second scan cadence and a manual `collect --force` agree.
    The **first** sight of a task is a baseline: its history is marked seen without
    producing events, or the first scan after this ships would fire one event per
    historical failure (two 502s and a zero-result run were sitting in the ledger).
    """
    cfg = cfg if cfg is not None else load_json(CFG_PATH, {})
    st = state if state is not None else load_json(STATE_PATH, {})
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    st.setdefault("tasks", {})
    poll_s = float(cfg.get("task_poll_seconds", 120))
    if (not force) and st.get("lastPollMs") and (now_ms - int(st["lastPollMs"])) < poll_s * 1000:
        return [], st
    every = int(cfg.get("task_review_every_runs", 6))
    max_hours = float(cfg.get("task_review_max_hours", 24))
    # Floor between two reviews of the same task. `every` counts *runs*, so its wall-clock
    # meaning depends on the trigger: six runs of a daily task is six days, six runs of an
    # hourly task is six hours. Without a floor an hourly task is reviewed four times a day
    # on the same unchanged ledger (2026-11-06: the PR-sweep task was reviewed at 15:19,
    # 21:21 and again at 03:18, six consecutive empty rounds each time). 0 = no floor, which
    # is what the selftests use; deployments set it in bin/config.json.
    min_hours = float(cfg.get("task_review_min_hours", 0) or 0)
    cap = int(cfg.get("task_run_seen_cap", 40))
    events = []
    if not fetch:
        return events, st
    tasks, why = fetch_tasks(cfg)
    if why:
        st["lastError"] = why
        st["lastPollMs"] = now_ms
        return events, st
    st.pop("lastError", None)
    for t in watched(cfg, tasks):
        tid = t.get("id")
        rec = st["tasks"].get(tid)
        fresh_task = rec is None
        if fresh_task:
            rec = st["tasks"][tid] = {
                "name": t.get("name"), "seenRunIds": [], "runsSinceReview": 0,
                "lastReviewMs": now_ms, "firstSeenMs": now_ms,
                "failureStreak": 0, "overlapStreak": 0,
                "reviewPending": False, "reviewEmittedRuns": 0,
                "anomalyEventMs": {}, "anomalySuppressed": {},
            }
        rec["name"] = t.get("name")
        rec["trigger"] = t.get("trigger")
        # A failure that the next fire already disproved is noise only when the next
        # fire is seconds away. 0 = off; a trigger whose interval cannot be read
        # (`daily 08:00`, `once …`) counts as "not a short schedule" and is reported.
        transient_max = float(cfg.get("task_transient_failure_max_interval_seconds", 60) or 0)
        interval_s = trigger_interval_seconds(t.get("trigger"))
        runs = fetch_runs(cfg, tid, limit=max(every * 3, 20))
        seen = set(rec.get("seenRunIds") or [])
        # Only settled runs are facts. An in-flight one is neither counted nor
        # remembered (see UNFINISHED_STATUSES): it will be picked up by a later poll
        # once it has a real outcome.
        unseen = [r for r in runs
                  if r.get("id") and r["id"] not in seen
                  and (r.get("status") or "").lower() not in UNFINISHED_STATUSES]
        for r in reversed(unseen):  # oldest first, so counters accumulate in order
            seen.add(r["id"])
            if fresh_task:
                # Baseline: the task's whole history is marked seen, and none of it
                # counts toward a review — otherwise the first scan after this ships
                # would ask to review 17 already-settled runs at once.
                continue
            status = (r.get("status") or "").lower()
            overlap = queued_overlap(r)
            # A dropped queue entry is not a run: it must not inflate the review
            # counter (the digest would then describe work that never happened) and
            # it says nothing about the task's health either way.
            if not overlap:
                rec["runsSinceReview"] = int(rec.get("runsSinceReview") or 0) + 1
            if overlap:
                rec["overlapStreak"] = int(rec.get("overlapStreak") or 0) + 1
            elif status in FAIL_STATUSES:
                rec["failureStreak"] = int(rec.get("failureStreak") or 0) + 1
                rec["overlapStreak"] = 0
            else:
                rec["failureStreak"] = 0
                rec["overlapStreak"] = 0
            ver = r.get("promptVersion")
            if ver and ver != rec.get("lastPromptVersion"):
                rec["promptVersionChangedAtMs"] = now_ms
            rec["lastPromptVersion"] = ver
            rec["lastRunId"] = r.get("id")
            rec["lastStartedAtMs"] = r.get("startedAt")
            # One overlap is the noise of a tight schedule; a streak is the schedule
            # itself being wrong (measured: `--every 30m` behind runs of ~60–90 min).
            starved_after = int(cfg.get("task_starved_after", 3) or 3)
            streak = int(rec.get("overlapStreak") or 0)
            if overlap and starved_after > 0 and streak and streak % starved_after == 0:
                events.append({
                    "id": event_id("task_run_starved", f"{tid}-{streak}"),
                    "kind": "task_run_starved", "priority": "medium",
                    "sessionId": "", "sessionName": (t.get("name") or "")[:80],
                    "summary": f"定时任务『{(t.get('name') or '')[:24]}』连续 {streak} 次被上一轮挤掉（这一轮从未运行）",
                    "detail": {"runId": r.get("id"), "taskId": tid, "task_id": tid,
                               "taskName": t.get("name"), "trigger": rec.get("trigger"),
                               "overlapStreak": streak,
                               "fix": "把 --every 调大（大于一轮的实际耗时），或让任务自己排队"},
                    "detectedAtMs": now_ms,
                })
            for kind, prio, summary, detail in anomalies(r):
                # A transient failure is still a run and still a failure — it keeps
                # counting toward the review, and `digest` still prints it under
                # 「异常」 from the ledger. What it must not do is wake the session:
                # the run 5 s later already proved the failure was a blip. The turn
                # is counted in the state record, so "the ledger says it failed but
                # nobody was told" is answerable after the fact.
                if (kind == "task_run_failed" and transient_max > 0
                        and interval_s is not None and interval_s <= transient_max
                        and followed_by_success(r, runs)):
                    rec["transientFailures"] = int(rec.get("transientFailures") or 0) + 1
                    rec["transientLastRunId"] = r.get("id")
                    continue
                # One wake per *fact*, not per run. A task on a 5-second interval
                # (`mesh-deliver`) turns a two-minute server outage into a dozen
                # high-priority events, and each one wakes this session for a whole
                # run — measured 2026-12-02 11:06–11:07: 12 `task_run_failed` events
                # for the same `Connection refused`, one wake each. The first failure
                # still reports immediately; repeats of the same kind for the same
                # task are folded until the cooldown expires, and the next event says
                # how many were folded. 0 = no coalescing (the code default, which is
                # what the selftests use; deployments set `task_anomaly_cooldown_minutes`
                # in bin/config.json — 30 is the value this deployment runs with).
                cool_ms = int(float(cfg.get("task_anomaly_cooldown_minutes", 0) or 0) * 60_000)
                last = (rec.get("anomalyEventMs") or {}).get(kind)
                if cool_ms > 0 and last is not None and now_ms - int(last) < cool_ms:
                    suppressed = rec.setdefault("anomalySuppressed", {})
                    suppressed[kind] = int(suppressed.get(kind) or 0) + 1
                    continue
                folded = int((rec.get("anomalySuppressed") or {}).get(kind) or 0)
                rec.setdefault("anomalyEventMs", {})[kind] = now_ms
                if folded:
                    rec["anomalySuppressed"][kind] = 0
                    summary = f"{summary}（此前同类的 {folded} 次已合并，未单独上报）"
                events.append({
                    "id": event_id(kind, r.get("id")), "kind": kind, "priority": prio,
                    "sessionId": "", "sessionName": (t.get("name") or "")[:80],
                    "summary": summary, "detail": dict(detail, taskId=tid,
                                                       taskName=t.get("name"),
                                                       foldedRepeats=folded),
                    "detectedAtMs": now_ms,
                })
        rec["seenRunIds"] = (list(rec.get("seenRunIds") or []) + [r["id"] for r in unseen])[-cap:]
        if fresh_task:
            st["lastPollMs"] = now_ms
            continue
        runs_since = int(rec.get("runsSinceReview") or 0)
        stale_review = (max_hours > 0 and runs_since > 0
                        and (now_ms - int(rec.get("lastReviewMs") or now_ms)) >= max_hours * 3600_000)
        # A run-count review is throttled by the floor; a failure streak is not — two
        # failures in a row are worth telling someone about now, not in twelve hours.
        reviewed_recently = (min_hours > 0 and rec.get("lastReviewMs")
                             and (now_ms - int(rec["lastReviewMs"])) < min_hours * 3600_000)
        due = ((runs_since >= every or stale_review) and not reviewed_recently) \
            or int(rec.get("failureStreak") or 0) >= 2
        # One pending review per task; a review that was emitted, acked and then
        # forgotten comes back once another `every` runs have piled up on top of it.
        if due and (not rec.get("reviewPending")
                    or runs_since - int(rec.get("reviewEmittedRuns") or 0) >= every):
            rec["reviewPending"] = True
            rec["reviewEmittedRuns"] = runs_since
            fails = sum(1 for r in runs[:runs_since] if (r.get("status") or "") in FAIL_STATUSES)
            stale_hours = int((now_ms - int(rec.get("lastReviewMs") or now_ms)) // 3600_000)
            # Say *why* this review is due. The summary used to report only the run
            # count, so a staleness/two-failure prompt read "已有 1 次运行未复盘" —
            # which looks like the counter is broken and hides the real reason (one
            # batch of six tasks fired at once on the 24h stale rule).
            if runs_since >= every:
                why_review = f"已有 {runs_since} 次运行未复盘"
            elif int(rec.get("failureStreak") or 0) >= 2:
                why_review = f"连续 {int(rec.get('failureStreak') or 0)} 次运行失败"
            else:
                why_review = f"已 {stale_hours} 小时未复盘（期间 {runs_since} 次运行）"
            # The digest is regenerated here, with the ledger and state this poll
            # already holds, so the path the event points at is current. It used to
            # be whatever the *previous* review left behind: six events just handed
            # out 24-hour-old digests, i.e. exactly the data that had already been
            # reviewed, and reading them would have re-reviewed old runs.
            digest_path = os.path.join(DIGEST_DIR, f"{tid}.md")
            try:
                digest(tid, cfg, out=digest_path, task=t, runs=runs, state=st,
                       say=lambda *_: None)
            except Exception as e:  # noqa: BLE001 — never block the event on this
                print(f"taskruns: digest for {tid} failed: {e}", file=sys.stderr)
            # A *command* task has no prompt to rewrite: its whole review is "does
            # the command still exit 0", and its digest is the same line repeated.
            # `mesh-deliver` runs every minute, so a medium review there is due every
            # 12 h with ~720 identical green rounds — one wake per half day to read
            # nothing. Keep the review (a stalled deliverer must still surface) but
            # let it ride the heartbeat at `low`; a window that contains a failed run
            # keeps medium, because then there is something to act on.
            #
            # `action`/`command` are absent from the `task list` row, so ask the task
            # itself; see `is_command_task`.
            cmd_only = is_command_task(cfg, t)
            review_prio = "low" if (cmd_only and fails == 0) else "medium"
            # `fails` only counts the runs the ledger fetch returned (≤30), while
            # `runs_since` can be hundreds — saying "其中 N 次失败" then reads like a
            # total when it is a window (2026-12-04: 724 unreviewed, 30 fetched).
            window = len(runs[:runs_since])
            fail_note = (f"（{'其中' if window >= runs_since else f'最近 {window} 次里'} "
                         f"{fails} 次失败）" if fails else "")
            events.append({
                "id": task_review_event_id(tid, runs_since, now_ms),
                "kind": "task_review", "priority": review_prio,
                "sessionId": "", "sessionName": (t.get("name") or "")[:80],
                "summary": f"定时任务『{(t.get('name') or '')[:24]}』{why_review}" + fail_note,
                # `task_id` is the documented key; `taskId` stays as an alias because
                # `list`/older readers spell it that way.
                "detail": {"task_id": tid, "taskId": tid, "taskName": t.get("name"),
                           "runsSinceReview": runs_since, "failedRuns": fails,
                           "trigger": t.get("trigger"), "dueReason": why_review,
                           "digest": digest_path},
                "detectedAtMs": now_ms,
            })
    st["lastPollMs"] = now_ms
    return events, st


def cmd_reviewed(rest, cfg, state=None, tasks=None, why="", now_ms=None, say=print):
    """`reviewed <task>` — reset the review counter for *that* task.

    An unknown target is an error, not a new task. The CLI used to fall back to
    the raw argument, so a mistyped or truncated id silently created a task
    record of its own: `reviewed` printed "counter reset" while the real task
    stayed at six unreviewed runs and asked again an hour later. A bookkeeping
    command that reports success for a target it never found is worse than one
    that refuses — the refusal costs a retry, the false success costs another
    full review cycle.
    """
    if not rest:
        say(__doc__)
        return 2
    if tasks is None:
        tasks, why = fetch_tasks(cfg)
    if why:
        say(why)
        return 1
    # Every id on the command line is reviewed, not just the first one.
    # 2026-11-21: passing eight ids printed one `counter reset` line and silently
    # left seven tasks unreviewed — the caller read "reviewed" as success for all
    # of them and the same events came back the next scan.
    rc = 0
    for target in rest:
        task, ambiguous = resolve_task(tasks, target)
        if task is None:
            known = ", ".join(f"{t.get('id')} ({t.get('name')})" for t in tasks) or "(none)"
            if ambiguous:
                say(f"ambiguous task id prefix {target!r}; it matches "
                    f"{', '.join(ambiguous)}. Give more characters or the full id.\n"
                    f"known tasks: {known}")
            else:
                say(f"no task matching {target!r}; reviewed needs a real task id or name.\n"
                    f"known tasks: {known}")
            rc = 1
            continue
        tid = task["id"]
        mark_reviewed(tid, state=state, now_ms=now_ms)
        say(f"reviewed: {tid} (counter reset)")
    return rc


def _ref_key(text):
    """A task reference compared the way prose repeats it: no separators, any case."""
    return re.sub(r"[^0-9a-z]", "", (text or "").lower())


def normalize_ref(ref):
    """The comparable core of whatever a reader copied: id, event id, or legacy event id.

    Three shapes have to resolve, and the last one is what a card actually shows:

      `tsk_6602…fe82`                            — the real id (`list` prints this)
      `evt_task_review_tsk_6602…fe82_6_498123`   — an event id, separators kept
      `evt_task_review_tsk6602…fe8214985`        — a legacy event id, where `event_id()`
                                                   stripped every separator and glued
                                                   the run/hour counters onto the id
    """
    s = (ref or "").strip()
    if s.startswith(TASK_REVIEW_PREFIX):
        s = s[len(TASK_REVIEW_PREFIX):]
        # The `_<runs>_<hour>` counters only ever follow the event-id prefix; a bare
        # `tsk_…` id must not have its own tail mistaken for one.
        s = re.sub(r"(_\d+)+$", "", s)
    return _ref_key(s)


def resolve_task(tasks, ref):
    """Find the task a `digest`/`reviewed` argument names.

    Exact id or exact name wins. A *unique* id prefix is accepted too, because the
    obvious way to get an id is to copy it from `list` — and `list` used to print it
    truncated, so the copy never matched and the command answered "no task matching"
    while the real task kept its counter. Ambiguity is reported, never guessed:
    resolving to the wrong task would reset the wrong counter, which is silent.

    The card and `inbox.py list` hand out an **event** id, not a task id (see
    `task_review_event_id` and `normalize_ref`), so a normalized match is tried last —
    after every literal reading, and still only when it is unique.
    """
    ref = (ref or "").strip()
    if not ref:
        return None, []
    for t in tasks:
        if ref in (t.get("id"), t.get("name")):
            return t, []
    prefixed = [t for t in tasks if (t.get("id") or "").startswith(ref)]
    if len(prefixed) == 1:
        return prefixed[0], []
    if len(prefixed) > 1:
        return None, [t.get("id") for t in prefixed]

    key = normalize_ref(ref)
    if not key:
        return None, []
    keys = [(_ref_key(t.get("id")), t) for t in tasks if t.get("id")]
    # 1. the reference names the id, or a prefix of it, once the separators are gone
    ahead = [t for k, t in keys if k.startswith(key)]
    if len(ahead) == 1:
        return ahead[0], []
    if len(ahead) > 1:
        return None, [t.get("id") for t in ahead]
    # 2. a legacy event id glued `<id><runs><hour>` together, so here the *id* is the
    #    prefix and the reference is the longer string. The glued tail is digits only
    #    (`…fe82` + `414985`) — that is what keeps a *typo'd* id (`tsk_demoXXXX`) from
    #    resolving to a real task and reporting a false "counter reset".
    behind = [(t, key[len(k):]) for k, t in keys if key.startswith(k)]
    behind = [(t, extra) for t, extra in behind if extra.isdigit() and len(extra) <= 12]
    if len(behind) == 1:
        return behind[0][0], []
    if len(behind) > 1:
        return None, [t.get("id") for t, _ in behind]
    return None, []


def clear_pending_review(task_id, state=None, now_ms=None):
    """Retire a *pending* review without claiming one was done.

    `mark_reviewed` is for the reviewer: it resets the counter and stamps
    `lastReviewMs`, i.e. "these runs have been looked at". The inbox has a second
    caller that must not say that — `inbox.py ack` retires an event the supervisor
    read and concluded needs nothing, and the runs behind it are still unreviewed.
    When that ack left `reviewPending` alone, the next poll re-emitted the same
    review (measured 2026-12-09 01:26: `每日日记摘要` had been reviewed at 00:22 and
    acked, and the card showed the same event again an hour later, because the flag
    still read "owed" and the guard on `collect()` only suppresses while it is set).

    So the two outcomes have to be spelled differently: a review clears the counter,
    an ack only clears the flag. This is the second one.
    """
    st = state if state is not None else load_json(STATE_PATH, {})
    rec = (st.setdefault("tasks", {})).get(task_id) or {}
    changed = bool(rec.get("reviewPending"))
    if changed:
        rec["reviewPending"] = False
        rec["reviewEmittedRuns"] = 0
    if state is None:
        save_json(STATE_PATH, st)
    return changed


def mark_reviewed(task_id, state=None, now_ms=None):
    st = state if state is not None else load_json(STATE_PATH, {})
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    rec = (st.setdefault("tasks", {})).setdefault(task_id, {})
    rec.update({"runsSinceReview": 0, "lastReviewMs": now_ms, "reviewPending": False,
                "reviewEmittedRuns": 0, "failureStreak": 0})
    if state is None:
        save_json(STATE_PATH, st)
    return st


# ------------------------------------------------------------------ digest


def _lines(text):
    return [ln.strip() for ln in (text or "").splitlines() if len(ln.strip()) >= 14]


def repeated_lines(bodies, min_runs=3):
    """Lines that show up in most runs — boilerplate, or a standing open item.

    The hourly task writes the same "跳过或风险" paragraph every round; that is
    either something the prompt should carry (so the run stops re-deriving it) or
    something the prompt is making it re-derive forever. Counting them turns a
    review from "read 6 runs" into "look at 3 lines".
    """
    counts = {}
    for body in bodies:
        for ln in set(_lines(body)):
            counts[ln] = counts.get(ln, 0) + 1
    need = min(min_runs, max(2, len(bodies)))
    return sorted(((n, ln) for ln, n in counts.items() if n >= need), reverse=True)


def digest(task_ref, cfg=None, runs_n=None, out=None, do_print=False,
           task=None, runs=None, state=None, say=print):
    """Write one review-able digest for `task_ref`; return its path.

    `task` / `runs` / `state` let a caller that already holds them (see `collect`)
    skip the extra `future task list` / `task runs` round-trips; without them the
    digest fetches its own. `say` is how the path or text leaves this function, so
    a background collector can stay silent (it used to print the path).
    """
    cfg = cfg if cfg is not None else load_json(CFG_PATH, {})
    st = state if state is not None else load_json(STATE_PATH, {})
    if task is None:
        tasks, why = fetch_tasks(cfg)
        if why:
            raise SystemExit(why)
        task, ambiguous = resolve_task(tasks, task_ref)
        if not task:
            if ambiguous:
                raise SystemExit(f"ambiguous task id prefix {task_ref!r}; it matches "
                                 f"{', '.join(ambiguous)}")
            raise SystemExit(f"no task matching {task_ref!r}")
    tid = task["id"]
    rec = (st.get("tasks") or {}).get(tid) or {}
    n = int(runs_n or max(int(rec.get("runsSinceReview") or 0), 6))
    if runs is None:
        runs = fetch_runs(cfg, tid, limit=min(max(n, 6), 30))
    rc, out_s, _ = future(cfg, ["task", "show", tid, "--json"])
    prompt, pver = "", None
    if rc == 0:
        try:
            t = json.loads(out_s)
            t = t.get("task", t)
            prompt, pver = t.get("prompt") or "", t.get("promptVersion")
        except Exception:  # noqa: BLE001
            pass
    # A **command** task has no prompt to rewrite, and its ledger row is the command
    # plus `exit N · Tt` — the same line every round. So three sections of this digest
    # are noise for it and signal for a prompt task: the run table's 「版本」 column is
    # always `vNone` (`promptVersion` is a prompt-task field), 「每轮都出现的行」 is just
    # the command echoed back, and 「各轮自述」 repeats that line N times. Measured: the
    # `mesh-deliver` review (`every 60s`, action `command`) handed out a 200-line digest
    # whose every section said "the same green round", and the review question it ends
    # with — 「要不要改提示词」 — has no object at all.
    #
    # So: keep the run table (status/duration are the only real content for a command
    # task), drop the version column, drop the repeated-line section (the command is
    # already printed above it), and replace the three questions with the two a command
    # task can actually answer. The command text itself still prints — it is the thing
    # under review.
    # Ask `task show` **first**: `collect` hands this function a task row taken from
    # `task list`, and that row carries neither `action` nor `command` (measured —
    # its keys are id/name/enabled/trigger/nextDueAt/queued/…). Branching on the row
    # is therefore always False, which is the same mistake PR #554 made for the review
    # priority. Only fall back to the row's own fields when the CLI cannot be reached,
    # so an unreadable answer degrades to the old behaviour instead of crashing.
    cmd_task, command = False, ""
    rc_cmd, out_cmd, _ = future(cfg, ["task", "show", tid, "--json"])
    if rc_cmd == 0:
        try:
            t = json.loads(out_cmd)
            t = t.get("task", t) if isinstance(t, dict) else t
            if isinstance(t, dict):
                cmd_task = (t.get("action") or "command") == "command"
                command = t.get("command") or ""
        except Exception:  # noqa: BLE001
            cmd_task = is_command_task(cfg, task)
            command = (task.get("command") or "") if cmd_task else ""
    else:
        cmd_task = is_command_task(cfg, task)
        command = (task.get("command") or "") if cmd_task else ""
    bodies = [run_text(r) for r in runs]
    L = []
    L.append(f"# 定时任务复盘 · {task.get('name')} ({tid})")
    L.append("")
    L.append(f"- trigger `{task.get('trigger')}` · enabled {task.get('enabled')} · "
             f"session retention `{task.get('sessionRetention')}`")
    if cmd_task:
        L.append(f"- **命令任务**（没有提示词可改）· `{command[:200]}`")
    else:
        L.append(f"- prompt: v{pver} · {len(prompt)} 字符")
    L.append(f"- 台账：本文件覆盖最近 {len(runs)} 次运行；自上次复盘以来 {rec.get('runsSinceReview', '?')} 次"
             f"（上次复盘 {time.strftime('%F %H:%M', time.localtime(int(rec.get('lastReviewMs') or 0) / 1000)) if rec.get('lastReviewMs') else '从未'}）")
    L.append("")
    L.append("> 这是只读摘录。`feedback` 全为 NULL 是实测事实（111 行无一填写），"
             "所以下面的判断只能基于运行自述，不要假设有人验收过。")
    L.append("")
    L.append("## 运行（新→旧）")
    L.append("")
    if cmd_task:
        # No 「版本」 column: `promptVersion` is a prompt-task field, so every row
        # would read `vNone` — a column that is always the same value is not data.
        L.append("| # | started | status | 用时 | 输出字数 |")
        L.append("|---|---|---|---|---|")
        for i, r in enumerate(runs, 1):
            st_ms, fi_ms = r.get("startedAt") or 0, r.get("finishedAt") or 0
            dur = f"{(fi_ms - st_ms) / 1000:.0f}s" if st_ms and fi_ms else "-"
            L.append(f"| {i} | {time.strftime('%m-%d %H:%M', time.localtime(st_ms / 1000)) if st_ms else '-'} "
                     f"| {(r.get('status') or ''):} | {dur} | {len(run_text(r))} |")
    else:
        L.append("| # | started | status | 版本 | 用时 | 输出字数 |")
        L.append("|---|---|---|---|---|---|")
        for i, r in enumerate(runs, 1):
            st_ms, fi_ms = r.get("startedAt") or 0, r.get("finishedAt") or 0
            dur = f"{(fi_ms - st_ms) / 1000:.0f}s" if st_ms and fi_ms else "-"
            L.append(f"| {i} | {time.strftime('%m-%d %H:%M', time.localtime(st_ms / 1000)) if st_ms else '-'} "
                     f"| {(r.get('status') or ''):} | v{r.get('promptVersion')} | {dur} | {len(run_text(r))} |")
    L.append("")
    fails = [r for r in runs if (r.get("status") or "") in FAIL_STATUSES]
    empties = [r for r in runs if (r.get("status") or "") == "completed" and not run_text(r)]
    if fails or empties:
        L.append("## 异常")
        L.append("")
        for r in fails:
            L.append(f"- **失败** {time.strftime('%m-%d %H:%M', time.localtime((r.get('startedAt') or 0) / 1000))}"
                     f" · `{(r.get('errorMessage') or '')[:200]}`")
        for r in empties:
            L.append(f"- **空输出** {time.strftime('%m-%d %H:%M', time.localtime((r.get('startedAt') or 0) / 1000))}"
                     f" · 状态 completed、结果为空（静默空跑）")
        L.append("")
    rep = repeated_lines(bodies) if not cmd_task else []
    if rep:
        L.append("## 每轮都出现的行（→ 该进提示词，或该让它别再重复推导）")
        L.append("")
        for cnt, ln in rep[:12]:
            L.append(f"- ×{cnt} · {ln[:220]}")
        L.append("")
    unc, risk = {}, {}
    for body in bodies:
        for ln in _lines(body):
            if UNCERTAIN.search(ln):
                unc[ln] = unc.get(ln, 0) + 1
            if RISK.search(ln):
                risk[ln] = risk.get(ln, 0) + 1
    for title, bag in (("反复自报的不确定 / 待办（→ 交替失败，或提示词缺一步）", unc),
                       ("反复出现的跳过 / 风险（→ 规则要不要改，或该它在提示词里一次说清）", risk)):
        if not bag:
            continue
        L.append(f"## {title}")
        L.append("")
        for ln, cnt in sorted(bag.items(), key=lambda kv: -kv[1])[:10]:
            L.append(f"- ×{cnt} · {ln[:220]}")
        L.append("")
    L.append("## 各轮自述（截断）")
    L.append("")
    if cmd_task:
        # The ledger row for a command task *is* the command plus `exit N · Tt`, so
        # printing all N of them is N copies of one line. Print the first and say how
        # many the rest are; a *changed* round still shows up in 「异常」 above.
        first = runs[0] if runs else {}
        L.append(f"### 1 · {(first.get('status') or '')} · v{first.get('promptVersion')}")
        L.append("")
        L.append(bodies[0] if bodies else "_（无输出）_")
        L.append("")
        if len(bodies) > 1:
            L.append(f"_其余 {len(bodies) - 1} 轮逐字相同（命令与退出码就是它的全部输出）；"
                     "变过的那一轮在上面的「异常」段。_")
            L.append("")
    else:
        for i, (r, body) in enumerate(zip(runs, bodies), 1):
            L.append(f"### {i} · {(r.get('status') or '')} · v{r.get('promptVersion')}")
            L.append("")
            if not body:
                L.append("_（无输出）_")
            else:
                head, tail = body[:700], body[-500:]
                L.append(head + ("\n…\n" + tail if len(body) > 1200 else ""))
            L.append("")
    if cmd_task:
        L.append("## 复盘要回答的两件事（命令任务没有提示词可改）")
        L.append("")
        L.append("1. **这条命令还在 exit 0 吗**：上面的运行表里有没有非 `completed`、耗时有没有变成常数以外的事？"
                 "退出码非 0 就去查它依赖的服务，而不是改提示词。")
        L.append("2. **它还需不需要每分钟跑**：一轮恒定耗时 × 触发频率就是它的成本；"
                 "没有新消息的那些轮全是白跑（`--wait` 已经挡掉一部分，挡不掉的那部分是空转）。"
                 "要改的是**触发间隔或 `--wait`**，不是提示词。")
        L.append("")
    else:
        L.append("## 复盘要回答的三件事")
        L.append("")
        L.append("1. **这次运行有没有白跑**：空输出、失败、或结论与上一轮完全相同？")
        L.append("2. **重复出现的自述**：上面「每轮都出现的行」「反复不确定」里，哪些应当写进提示词、哪些应当删掉？")
        L.append("3. **要不要改提示词**：要 → `future task show <id> --json | jq -r .prompt > /tmp/t.md`（先取库里当前版本，"
                 "绝不用本地旧副本）→ 改 → `future task edit <id> --prompt-file`；不要 → 也只记录结论。")
        L.append("")
    L.append(f"收尾：`python3 bin/taskruns.py reviewed {tid}`，并把结论写进 "
             f"`reports/decisions/$(date +%F).md`（做了什么 / 依据 / 回退 = `future task prompt revert {tid}`）。")
    text = "\n".join(L) + "\n"
    path = out or os.path.join(DIGEST_DIR, f"{tid}.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = atomicio.unique_tmp(path)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
    if do_print:
        say(text)
    else:
        say(path)
    return path


def main(argv):
    cfg = load_json(CFG_PATH, {})
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    as_json = "--json" in rest
    if cmd == "collect":
        events, st = collect(cfg, force="--force" in rest,
                             fetch="--no-fetch" not in rest)
        if "--no-write" not in rest:
            save_json(STATE_PATH, st)
        if as_json:
            print(json.dumps({"events": events, "watch": len(st.get("tasks") or {})},
                             ensure_ascii=False, indent=1))
        else:
            for e in events:
                print(f"{e['id']} [{e['priority']}] {e['kind']} :: {e['summary']}")
            print(f"-- {len(events)} event(s), {len(st.get('tasks') or {})} task(s) watched")
        return 0
    if cmd == "list":
        st = load_json(STATE_PATH, {})
        # Which of the ledger's tasks still exist? A deleted task keeps its record: the
        # ledger is append-only history, so `硬盘清理（每 3 小时）` stayed in `list` for a
        # day after the user removed it and a review read it as live work. Ask the CLI
        # once; if it is unavailable, say so instead of silently claiming they all exist.
        live_ids, live_why = None, ""
        try:
            tasks, live_why = fetch_tasks(cfg)
            live_ids = {t.get("id") for t in tasks if t.get("id")}
        except Exception as exc:  # noqa: BLE001 - display must not die with the CLI
            live_why = str(exc)
        rows = []
        for tid, rec in (st.get("tasks") or {}).items():
            rows.append({"taskId": tid, "name": rec.get("name"), "trigger": rec.get("trigger"),
                         "runsSinceReview": rec.get("runsSinceReview"),
                         "failureStreak": rec.get("failureStreak"),
                         "reviewPending": bool(rec.get("reviewPending")),
                         "lastRunId": rec.get("lastRunId"),
                         "inRegistry": None if live_ids is None else tid in live_ids})
        if as_json:
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        else:
            for r in rows:
                # Print the id whole: the resolver rejects an id that is not the one
                # in the registry, and a truncated one looks usable but is not.
                gone = "已删除（台账保留）" if r["inRegistry"] is False else ""
                print(f"{r['taskId']} {r['name']} · 未复盘 {r['runsSinceReview']} · "
                      f"连续失败 {r['failureStreak']} · {'待复盘' if r['reviewPending'] else ''}"
                      + (f" · {gone}" if gone else ""))
            if live_ids is None:
                print(f"-- 活任务名单取不到，上面未标「已删除」：{live_why}")
            print(f"-- {len(rows)} task(s)")
        return 0
    if cmd == "digest":
        if not rest or rest[0].startswith("-"):
            print(__doc__)
            return 2
        n = None
        out = None
        for i, a in enumerate(rest):
            if a == "--runs" and i + 1 < len(rest):
                n = int(rest[i + 1])
            if a == "--out" and i + 1 < len(rest):
                out = rest[i + 1]
        digest(rest[0], cfg, runs_n=n, out=out, do_print="--print" in rest)
        return 0
    if cmd == "reviewed":
        return cmd_reviewed(rest, cfg)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
