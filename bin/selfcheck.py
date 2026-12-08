#!/usr/bin/env python3
"""Local checks gate for this repo. Run before every push / PR.

    python3 bin/selfcheck.py            # all checks
    python3 bin/selfcheck.py --quick    # skip the slow ones

Exit 0 = green (safe to push and let the PR auto-merge).
Exit 1 = at least one check failed; do NOT push / do NOT merge.

This is the "本地检查" AGENTS.md §4 requires to have actually run — it is what
the PR's CI workflow runs too, so a green run here and a green CI agree.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from toolpath import bash_exe  # noqa: E402


def run(cmd: list[str], cwd: str = ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def check(name: str, fn) -> bool:
    try:
        ok, detail = fn()
    except Exception as exc:  # a broken check is a red check, never a green one
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    print(f"{'ok  ' if ok else 'FAIL'}  {name}" + (f"  :: {detail}" if detail else ""))
    return ok


# ---------------------------------------------------------------- checks


def check_python_syntax() -> tuple[bool, str]:
    bad = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in {".git", "__pycache__", ".worktrees", "node_modules"}]
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            path = os.path.join(dirpath, fn)
            p = run([sys.executable, "-m", "py_compile", path])
            if p.returncode != 0:
                bad.append(os.path.relpath(path, ROOT))
    return (not bad), (", ".join(bad[:5]) if bad else "all .py compile")


def check_shell_syntax() -> tuple[bool, str]:
    bin_dir = os.path.join(ROOT, "bin")
    bash = bash_exe()
    if not bash:
        return False, ("no bash found (PATH, $BASH, or the Git Bash prefixes); "
                       "bin/watchd.sh cannot be checked or run")
    bad = []
    for fn in sorted(os.listdir(bin_dir)):
        if not fn.endswith(".sh"):
            continue
        p = run([bash, "-n", os.path.join(bin_dir, fn)])
        if p.returncode != 0:
            bad.append(fn)
        elif b"\r\n" in open(os.path.join(bin_dir, fn), "rb").read():
            # A CRLF `#!/bin/bash` makes Git Bash answer `$'\r': command not found`
            # for every line. core.autocrlf=true on Windows would otherwise hand
            # this checkout CRLF scripts and the daemon would never start.
            bad.append(f"{fn} (CRLF line endings)")
    return (not bad), (", ".join(bad) if bad else "all bin/*.sh parse")


def check_json() -> tuple[bool, str]:
    bad = []
    for fn in (os.path.join("bin", "config.json"),):
        try:
            json.load(open(os.path.join(ROOT, fn), encoding="utf-8"))
        except Exception as exc:
            bad.append(f"{fn}: {exc}")
    return (not bad), ("; ".join(bad) if bad else "bin/config.json parses")


def check_guard_selftest() -> tuple[bool, str]:
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_deny.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_approvals_selftest() -> tuple[bool, str]:
    """Auto-approval must find every parked request without asking every session.

    The cycle used to run one `future session approvals` per session every 30 s on a
    few hundred sessions, so almost all of its work was spawning CLI processes (each
    leaving a log pair that is never cleaned up) to learn that nothing was pending.
    The narrowing has two ways to go wrong, and both are pinned in
    `selftest_approvals.py` against a fake `future` executable that counts spawns:
    it can miss a request (a parked run is still `isStreaming`; a new request bumps
    `updatedAtMs`), or it can quietly change a decision (deny list, per-cycle and
    per-hour budgets, PAUSE, excluded sessions).
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_approvals.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_scan_selftest() -> tuple[bool, str]:
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_scan.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_scan_transient_selftest() -> tuple[bool, str]:
    """The `failed_run` / `run_error` downgrader has to stay wired, or every failure wakes someone.

    `scan.transient_failure()` is the only thing between a transport blip and a `high`
    event that spends a whole wake on news the session already retried away. It carries
    its own assertions (`bin/selftest_scan_transient.py`, both directions), but nothing
    *ran* that file: it was not in `CHECKS` below, so the gate stayed green while the
    judgement it pins was untested. Measured 2026-12-08 — the file existed and passed
    by hand while `selfcheck.py` reported 41/0.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_scan_transient.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_scan_structure_selftest() -> tuple[bool, str]:
    """`scan.py`'s `main()` must still be one function, and watchd must notice when it isn't.

    Nothing in the behaviour tests can see the failure that cost 18.4 hours of blindness:
    a column-0 `def` pasted inside `main()` ends it *legally*, the rest of the function
    becomes dead code, and the process still exits 0 with two plausible log lines. Only a
    structural assertion sees it (`selftest_scan_structure.py`, which also re-introduces
    the break to prove it turns red), plus an endpoint assertion in `bin/watchd.sh` on the
    round's closing `[scan] sessions=` line.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_scan_structure.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_blind_selftest() -> tuple[bool, str]:
    """The third silence: the loop is up, `health.json` says ok, and nothing advances.

    `state/watchd.pid` proves the watcher exists and `health.json`'s `ok` is frozen at the
    last round that finished, so both said "healthy" throughout the 18.4-hour episode
    (`docs/gotcha-scan.md` B15). `state/state.json: lastScanTs` is the only evidence a
    round completed; `selftest_blind.py` pins that a frozen one is reported once, with a
    stable signature, and that a fresh one — or a dead watcher — is not this check's news.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_blind.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_decide_selftest() -> tuple[bool, str]:
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_decide.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_active_user_quiet() -> tuple[bool, str]:
    """The "user is mid-conversation" rule is wired to its four ends.

    It silences a wake, so every one of its four ends being present is what makes the
    silence reviewable: the two knobs in `bin/config.json` (not literals inside the
    rule), the `questionLike` signal `scan.py` puts on the event (the safety valve —
    a session really asking something must keep waking us), and the ack through
    `inbox.ack` (so a suppressed event lands in handled.jsonl instead of vanishing).
    Losing any one of them turns a rule into an opinion. `selftest_decide.py` pins the
    behaviour; this pins the wiring that behaviour depends on.
    """
    problems = []
    try:
        cfg = json.load(open(os.path.join(ROOT, "bin", "config.json"), encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"bin/config.json unreadable: {exc}"
    quiet = cfg.get("active_user_quiet_minutes")
    runs = cfg.get("active_user_min_run")
    if not isinstance(quiet, (int, float)) or quiet <= 0:
        problems.append("bin/config.json: active_user_quiet_minutes missing or off")
    if not isinstance(runs, int) or runs < 1:
        problems.append("bin/config.json: active_user_min_run missing or off")
    decide_src = open(os.path.join(ROOT, "bin", "decide.py"), encoding="utf-8").read()
    scan_src = open(os.path.join(ROOT, "bin", "scan.py"), encoding="utf-8").read()
    if 'cfg.get("active_user_quiet_minutes"' not in decide_src:
        problems.append("bin/decide.py does not read active_user_quiet_minutes from config")
    if 'cfg.get("active_user_min_run"' not in decide_src:
        problems.append("bin/decide.py does not read active_user_min_run from config")
    if '"questionLike"' not in scan_src:
        problems.append("bin/scan.py no longer records questionLike (the safety valve loses its input)")
    if "inbox_mod.ack(" not in decide_src:
        problems.append("bin/decide.py retires events without inbox.ack (unauditable suppression)")
    if '"questionLike") is False' not in decide_src:
        problems.append("bin/decide.py no longer requires questionLike to be exactly False")
    return (not problems), ("; ".join(problems) if problems
                            else f"knobs {quiet}min/{runs} runs, questionLike read, ack auditable")


def check_idle_declared_wiring() -> tuple[bool, str]:
    """The self-declared-idle rule is wired to its ends, and to one marker.

    It silences a wake, so an unwired half is only noticed the day a session that
    really stopped goes unanswered. What has to stay true:

      * **one marker, one spelling** — the scanner's `IDLE_MARKER` is the only place
        the literal is defined in `bin/`; a second copy drifts into a marker that the
        producer writes and the consumer does not look for (and the reverse: the rule
        quietly stops firing, which is the state this rule exists to leave). This
        check reads the constant rather than spelling it, so it is not itself a copy.
      * `scan.py` **stamps the event** (`detail["idleDeclared"]`) and computes
        `questionLike` on the marker-stripped text, so a marker after a question
        cannot hide it.
      * `decide.py` requires the full combination — `low`, `questionLike is False`,
        `idleDeclared is True` — and retires the event through `inbox.ack`, so the
        suppression lands in `handled.jsonl` instead of vanishing.
      * the off switch lives in `bin/config.json`, next to the other one.
      * `docs/architecture.md` says what the marker means (and carries its spelling),
        since that is where the kind table's reader looks.
    """
    import scan as scan_mod

    marker = scan_mod.IDLE_MARKER
    problems = []
    bin_dir = os.path.join(ROOT, "bin")
    holders = []
    for name in sorted(os.listdir(bin_dir)):
        if not name.endswith(('.py', '.sh')):
            continue
        try:
            if marker in open(os.path.join(bin_dir, name), encoding="utf-8").read():
                holders.append(name)
        except OSError:
            continue
    if holders != ["scan.py"]:
        problems.append(f"the idle marker is spelled in {holders or 'no file'} — it must be "
                        "defined once, in bin/scan.py")
    try:
        cfg = json.load(open(os.path.join(ROOT, "bin", "config.json"), encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"bin/config.json unreadable: {exc}"
    if cfg.get("idle_declared_suppress") is not True:
        problems.append("bin/config.json: idle_declared_suppress is not true")
    scan_src = open(os.path.join(ROOT, "bin", "scan.py"), encoding="utf-8").read()
    decide_src = open(os.path.join(ROOT, "bin", "decide.py"), encoding="utf-8").read()
    arch = open(os.path.join(ROOT, "docs", "architecture.md"), encoding="utf-8").read()
    if 'detail["idleDeclared"] = True' not in scan_src:
        problems.append("bin/scan.py no longer stamps detail.idleDeclared on the event")
    if "looks_like_question(strip_idle_marker(" not in scan_src:
        problems.append("bin/scan.py computes questionLike without stripping the marker "
                        "(a marker after a question would hide it)")
    if 'cfg.get("idle_declared_suppress"' not in decide_src:
        problems.append("bin/decide.py does not read idle_declared_suppress (no off switch)")
    if 'detail.get("questionLike") is not False or detail.get("idleDeclared") is not True' not in decide_src:
        problems.append("bin/decide.py no longer requires questionLike False AND idleDeclared True")
    if 'e.get("priority") != "low"' not in decide_src:
        problems.append("bin/decide.py no longer limits the marker to low-priority stops")
    if "self_declared_idle(" not in decide_src:
        problems.append("bin/decide.py no longer calls self_declared_idle")
    if "inbox_mod.ack(" not in decide_src:
        problems.append("bin/decide.py retires events without inbox.ack (unauditable suppression)")
    if marker not in arch:
        problems.append("docs/architecture.md does not document the idle marker")
    return (not problems), ("; ".join(problems) if problems
                            else "one marker in bin/scan.py, combined gate in decide, off switch, documented")


def check_inbox_selftest() -> tuple[bool, str]:
    """One live event per (session, kind) — and the folded ones are recorded.

    The card put one session on it three times (user, 2026-10-16: 「待处理事件一个
    会话出现了多条，为什么不能只使用最后一条呢」). The fold that fixes it must move the
    superseded event to `inbox/handled.jsonl`, because the ids on the card are the ack
    handles: an event that is hidden but never retired would keep counting in
    `pendingCount` and keep riding the heartbeat. The source pin below is the other
    half — the rule only matters if the wake gate applies it before it builds the card.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_inbox.py")])
    tail = (p.stdout or "").strip().splitlines()
    if p.returncode != 0:
        return False, (tail[-1] if tail else f"exit {p.returncode}")
    decide_src = open(os.path.join(ROOT, "bin", "decide.py"), encoding="utf-8").read()
    if "apply_fold(" not in decide_src or "fold_superseded_kinds" not in decide_src:
        return False, "bin/decide.py no longer folds superseded events before building the card"
    return True, (tail[-1] if tail else "ok")


def check_prompt_split() -> tuple[bool, str]:
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_prompt.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_notice_selftest() -> tuple[bool, str]:
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_notice.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_taskruns_selftest() -> tuple[bool, str]:
    """A run must become an event exactly once, and a review must ask for itself.

    The whole point of `taskruns.py` is that it is not remembered into existence: a
    task whose session is deleted leaves only its ledger, and the review has to be
    triggered by that ledger (user, 2026-10-21). The selftest pins the three
    properties that make it trustworthy — history is baselined rather than replayed,
    one run never yields two events, and the counter reaches a review on its own.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_taskruns.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_balance_log_selftest() -> tuple[bool, str]:
    """The accounting the daily briefing quotes, and the copy actually installed.

    `bin/balance_log.py` is the source; the 08:30 briefing calls
    `~/.future/bin/balance-log`. An untracked, untested script that a task depends
    on fails silently — the only symptom is a missing section in the briefing — so
    the source lives here with tests, and a local install that diverges from it is
    a red check rather than a slow drift.

    The drift half is skipped when no install exists (CI has none): it is a
    deployment check, not a repository property.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_balance_log.py")])
    tail = (p.stdout or "").strip().splitlines()
    if p.returncode != 0:
        return False, (tail[-1] if tail else f"exit {p.returncode}")
    import hashlib
    import pathlib
    src = pathlib.Path(ROOT) / "bin" / "balance_log.py"
    dst = pathlib.Path(os.path.expanduser("~/.future/bin/balance-log"))
    if not dst.exists():
        return True, "logic ok; no local install to compare"
    same = hashlib.sha256(src.read_bytes()).hexdigest() == hashlib.sha256(dst.read_bytes()).hexdigest()
    if same:
        return True, "logic ok; installed copy identical"
    return False, ("installed copy differs from bin/balance_log.py — run "
                   "`python3 bin/balance_log.py install` (the 08:30 briefing calls the installed one)")


def check_ensure_append_selftest() -> tuple[bool, str]:
    """Editing the manual must not make every wake carry it twice.

    The manual lives in the system prompt; editing `prompts/append.md` invalidates the
    canary record and the composer falls back to `full`, re-sending it in the message
    (the user noticed: 「怎么上条信息中把操作手册又重复了一遍」, 2026-10-16). The wake path
    now heals itself, and both directions of that decision are pinned in
    `selftest_ensure_append.py` — re-apply the recoverable case, and *not* retry a
    binary that cannot support the append.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_ensure_append.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_memlint_selftest() -> tuple[bool, str]:
    """The nightly memory lint must keep both its precision and its teeth.

    `unmarked-supersession` matched a *vocabulary*, so any file that used 不再/修正/后来
    once was reported — 9 findings in one workspace on 2026-11-06, none of them a
    voided claim, and each one burned a slice of the dreaming run. The narrowed rule
    needs the act, not the word (a replacing verb **and** a reference to the earlier
    statement, on one line). Both halves are pinned in `memlint.py --selftest`, and
    this check is what makes the pin actually run: without it a silent widening (or a
    detector narrowed until it never fires) costs a night's budget per regression.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "memlint.py"), "--selftest"])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_roll_selftest() -> tuple[bool, str]:
    """The supervisor must outlive its own context: compact before replacing.

    The user asked (2026-10-16) for a long conversation to be compacted rather
    than replaced — 「能不能不要开启新会话，而是删除总管会话的历史部分，然后进行压缩」.
    Rolling anyway silently ignores that; never falling back to rolling wedges the
    session (the 2026-10-15 incident). Both directions are pinned in
    `selftest_roll.py`.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_roll.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_liveness_selftest() -> tuple[bool, str]:
    """Liveness must be provable from the supervisor's own context.

    The probe the briefing used (`launchctl print gui/…`) cannot run here at all,
    so it could not report a dead watcher. `bin/liveness.py` derives liveness from
    the facility's own evidence (health freshness + watchd pid) and can heal;
    `selftest_liveness.py` pins that each half fails on its own evidence.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_liveness.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_prune_selftest() -> tuple[bool, str]:
    """`logs/` stays bounded without losing what a diagnosis needs.

    Two opposite failure modes: per-run logs pile up forever, and append-only
    logs (a live writer holds the path) grow without bound. `selftest_prune.py`
    pins that the first expire by age and the second are truncated in place —
    unlinking an append-only log would silently keep receiving writes.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_prune.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")

def check_rescue_selftest() -> tuple[bool, str]:
    """`rescue_commits.py` must call a squash-merged branch "already there".

    Its report is read as "these branches would be lost if this machine died", so a
    false positive is not noise — 27 of them buried the one real case. The judgement
    is content-containment now, not ancestry, and `selftest_rescue.py` pins both
    scenarios (squash-merged ⇒ not offered; really unmerged ⇒ offered) with the
    ancestry precondition asserted, so the squash half cannot pass by accident.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_rescue.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_lock_selftest() -> tuple[bool, str]:
    """The supervisor's single-flight lock has to actually exclude.

    It did not until 2026-10-16: `acquire` recorded its own short-lived pid, so
    the next turn saw a dead pid and stole the lock, and two supervisor sessions
    wrote the records and opened PRs at once. `selftest_lock.py` pins that a fresh
    hold blocks the next turn even though the holder's pid is gone.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_lock.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_dispatch_selftest() -> tuple[bool, str]:
    """The registry that makes an opened session a tracked promise.

    `bin/dispatch.py` exists because "open more sessions and follow up on all of
    them" fails in the second half: an untracked session comes back later as an
    ordinary `new_session` row and gets acked. Its selftest pins the three things the
    wake card depends on — a row without an acceptance check is refused, a close
    hides rather than rewrites, and pruning never resurrects a finished row.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "dispatch.py"), "--selftest"])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_trigger_selftest() -> tuple[bool, str]:
    """The ingestion path: one fact once, the body off the card, a stranger cannot buy a wake.

    `bin/trigger.py` is the only way an outside app can put something in the inbox, and its
    promises are the kind that fail silently: a duplicated fact shows as two card lines, a
    body that reached the card looks like an instruction, and a stranger's `high` priority
    would spend the event budget. All three are pinned here rather than described.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "trigger.py"), "--selftest"])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_service_probe_selftest() -> tuple[bool, str]:
    """The silent-failure probe: quiet when healthy, exactly one event when not.

    `KeepAlive` restart-loops a service that dies during import without reporting
    anything, so the embedding service stayed dead for about two weeks: every index
    run failed with `connection refused`, 1313 recordings never entered the index,
    and no event said so. A detector for that class has two ways to fail invisibly:
    it wakes on a healthy service (an expensive false alarm every gap), or it stops
    firing (the original silence, now with a script implying otherwise). Both are
    pinned in `selftest_service_probe.py`; the wiring below keeps the scan calling it
    and the config carrying its knobs.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_service_probe.py")])
    tail = (p.stdout or "").strip().splitlines()
    if p.returncode != 0:
        return False, (tail[-1] if tail else f"exit {p.returncode}")
    problems = []
    try:
        cfg = json.load(open(os.path.join(ROOT, "bin", "config.json"), encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"bin/config.json unreadable: {exc}"
    for key in ("service_probe_minutes", "service_probe_report_minutes"):
        if not isinstance(cfg.get(key), (int, float)) or cfg.get(key) <= 0:
            problems.append(f"bin/config.json: {key} missing or off")
    if cfg.get("service_probe_enabled") is not True:
        problems.append("bin/config.json: service_probe_enabled is not true by default")
    scan_src = open(os.path.join(ROOT, "bin", "scan.py"), encoding="utf-8").read()
    if "import service_probe" not in scan_src or "service_probe.probe(" not in scan_src:
        problems.append("bin/scan.py no longer calls the service probe")
    if 'cfg.get("service_probe_enabled"' not in scan_src:
        problems.append("bin/scan.py does not read service_probe_enabled from config")
    return (not problems), ("; ".join(problems) if problems else (tail[-1] if tail else "ok"))


def check_send_selftest() -> tuple[bool, str]:
    """The timing rule for relays: never send into a session that is mid-run.

    A relay composed from a pre-run snapshot is read only *after* the target's
    run in flight, so it answers a superseded state (`docs/gotcha-send.md` A3
    measured 31 minutes late). The check also pins the absence of side effects
    on a refusal — recording one would burn the target's send quota for a message
    that was never delivered.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_send.py")])
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else f"exit {p.returncode}")


def check_send_guard_invocation() -> tuple[bool, str]:
    """`bin/send.py` must run `bin/guard.py` with the interpreter, not via `future`.

    `send.run()` prepends the `future` binary to whatever it is given, so passing
    a python path to it executed `future python3 …/guard.py`. That stayed invisible
    while an unknown group printed the help and exited 0 (the guard silently passed
    every send); once PR #1107 made an unknown group an error, every send was
    refused with a blank `guard:` line. Pin the correct call shape here.
    """
    text = open(os.path.join(ROOT, "bin", "send.py"), encoding="utf-8").read()
    bad = 'run([sys.executable, os.path.join(WATCH, "bin", "guard.py")'
    if bad in text:
        return False, "bin/send.py passes guard.py to run() (which prefixes `future`)"
    if 'run_py([os.path.join(WATCH, "bin", "guard.py")' not in text:
        return False, "bin/send.py no longer calls guard.py through run_py()"
    return True, "guard.py is invoked with the interpreter"


def check_relay_format() -> tuple[bool, str]:
    """A relayed message must be framed by send.frame(), and counted by guard.

    The user asked (2026-10-16) for the supervisor's messages to render as proper
    Markdown: the old `[会话总管 …]` first line read as a stray bracketed token.
    He then asked for the *redundant fields* to go — the 56-character session id
    and the metadata blockquote that said `会话总管` a second time. Framing and
    *counting* are linked: if send stops emitting the heading, or the guard stops
    recognising it, the anti-loop limit silently loosens. `非用户本人` is pinned
    because it is the one field a target must not misread (its authority is this
    facility, not the user) and it was the easiest one to lose while trimming.
    """
    send_src = open(os.path.join(ROOT, "bin", "send.py"), encoding="utf-8").read()
    guard_src = open(os.path.join(ROOT, "bin", "guard.py"), encoding="utf-8").read()
    problems = []
    if "RELAY_HEADING = \"### 会话总管转达\"" not in send_src:
        problems.append("send.py lost the relay heading")
    if "text = frame(" not in send_src:
        problems.append("send.py no longer frames the body")
    if "非用户本人" not in send_src:
        problems.append("send.py dropped the not-the-user marker")
    if '"> **来自**' in send_src or "meta +=" in send_src:
        problems.append("send.py re-introduced the metadata blockquote")
    if "\"会话总管转达\"" not in guard_src:
        problems.append("guard.py does not count the new heading")
    if '"[会话总管"' not in guard_src:
        problems.append("guard.py dropped the legacy marker (old sends would uncount)")
    # Timing rule (user, 2026-10-16): a session that is still mid-run must not be
    # relayed into now — wait for the next wake. Losing this silently restores
    # the stale-snapshot sends that A3 documents.
    if "def busy(" not in send_src or "isStreaming" not in send_src:
        problems.append("send.py no longer checks whether the target is mid-run")
    if "return 3" not in send_src:
        problems.append("send.py no longer defers (distinct exit code) on a mid-run target")
    # One topic line only: the header carries it, so a body-level one must be
    # folded in rather than delivered twice (user, 2026-10-16).
    if "def take_body_topic(" not in send_src or "BODY_TOPIC" not in send_src:
        problems.append("send.py lost the body-topic fold (relays would show two 主题 lines)")
    # Never relay into a session the goal plane drives (user, 2026-10-16), and never
    # let that rule silence the supervisor's own channel.
    if "def goal_owned(" not in send_src or "GOAL_BOUNDARY_MARKER" not in send_src:
        problems.append("send.py no longer refuses goal-launched sessions")
    if "worker_sessions(" not in send_src:
        problems.append("send.py lost the exact goal-worker signal (the plane's own binding)")
    if "def worker_sessions(" not in open(os.path.join(ROOT, "bin", "goal_sessions.py"),
                                           encoding="utf-8").read():
        problems.append("bin/goal_sessions.py lost worker_sessions() — renamed workers would "
                        "wake the supervisor again (measured 2026-10-16)")
    if "supervisor_session()" not in send_src:
        problems.append("send.py lost the supervisor carve-out for the goal rule")
    # ... and the same rule must hold on the WAKE side (user, 2026-10-16: a goal
    # session must not wake the supervisor either). One definition, two gates:
    # `bin/goal_sessions.py` holds the detection, both scripts import it.
    if not os.path.exists(os.path.join(ROOT, "bin", "goal_sessions.py")):
        problems.append("bin/goal_sessions.py (the shared goal-session rule) is gone")
    scan_src = open(os.path.join(ROOT, "bin", "scan.py"), encoding="utf-8").read()
    if "skip_goal_session(" not in scan_src or "scan_skip_goal_sessions" not in scan_src:
        problems.append("bin/scan.py no longer skips goal sessions (workers would wake the supervisor)")
    if "supervisor_session()" not in scan_src:
        problems.append("bin/scan.py lost the supervisor carve-out (the supervisor must wake itself)")
    # The name signal alone misses a *renamed* worker, which is how two sessions of a
    # live goal kept waking the supervisor after the exemption shipped (2026-10-16).
    # The plane's own binding is the exact signal; scan.py must pass it through.
    if "worker_sessions(" not in scan_src or "goal_workers" not in scan_src:
        problems.append("bin/scan.py no longer uses the exact goal-worker binding")
    # Never *deliver* a message whose whole content is "take note" (user,
    # 2026-10-16: 「不需要会话再做任何事情的情况，那就不要发消息给会话了吧」). The
    # record belongs in journal/reports; a send would start a run in the target to
    # tell it to do nothing. Pinned here because a quiet gate that quietly stops
    # working is invisible: relays simply get delivered again.
    if "def quiet_intent(" not in send_src or 'QUIET_LABEL = "' not in send_src:
        problems.append("send.py lost the no-action awareness gate (quiet relays get delivered)")
    if "return 5" not in send_src:
        problems.append("send.py no longer refuses a no-action relay with its own exit code")
    # A new feature gets a new session (user, 2026-10-16): reusing one carries its
    # history into the work. `--new` is how the supervisor does that, and it needs
    # the `session status` fallback because a freshly created session is not in the
    # session list yet — losing either half silently returns to reusing sessions.
    if "def create_session(" not in send_src or "--new" not in send_src:
        problems.append("send.py lost `--new` (new features would reuse a session)")
    if "def resolve_cwd(" not in send_src or "read_state" not in send_src:
        problems.append("send.py lost the cwd fallback for a just-created session")
    return (not problems), ("; ".join(problems) if problems else
                            "relay framed + counted, no redundant fields, mid-run deferred, "
                            "no-action relays refused")


def check_no_secrets() -> tuple[bool, str]:
    """The repo is mirrored to GitHub: passwords/keys/tokens must never be committed."""
    tracks = run(["git", "ls-files"])
    files = [f for f in tracks.stdout.splitlines() if os.path.isfile(os.path.join(ROOT, f))]
    blanks = [f for f in files if "BLANK" in f or "占位" in f]
    patterns = [
        (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key block"),
        (r"\bgh[pousr]_[A-Za-z0-9]{16,}", "github token"),
        (r"\bsk-[A-Za-z0-9]{20,}", "api key"),
        (r"\bAKIA[0-9A-Z]{16}\b", "aws key"),
        (r"\b(?:password|passwd|secret|api_?key|token)\s*[:=]\s*[\"'][^\"'\s]{12,}[\"']", "inline credential"),
    ]
    hits = []
    for f in files + blanks:
        try:
            text = open(os.path.join(ROOT, f), encoding="utf-8", errors="ignore").read()
        except Exception:
            continue
        for pat, label in patterns:
            if re.search(pat, text):
                hits.append(f"{f} ({label})")
    return (not hits), (", ".join(hits[:5]) if hits else f"{len(files)} tracked files clean")


def check_runtime_files_ignored() -> tuple[bool, str]:
    """Files that carry other sessions' text must stay out of git.

    On 2026-10-16 an edit to .gitignore dropped a newline, fusing
    `state/approvals.jsonl` and `state/msg-*.txt` into one rule. Path matching
    then stopped covering the message spool files, which hold other sessions'
    verbatim text — they showed up as untracked and a `git add -A` would have
    committed them. Probe the rules instead of trusting the file's shape.

    2026-10-16 (same class, found by use): `bin/notice.py` and `bin/directives.py`
    shipped tracked while their state files were never added to .gitignore, so the
    very first `notice.py add` left `state/notices.jsonl` untracked — one `git add -A`
    in a later round would have committed other sessions' verbatim text. Both paths
    are probed below.
    """
    probes = ["state/msg-anything.txt", "state/any-new-file.jsonl", "state/SNAPSHOT.md",
              "inbox/pending.jsonl", "inbox/archive/anything.jsonl",
              ".private/identity.md"]
    leaked = [p for p in probes if run(["git", "check-ignore", "-q", p]).returncode != 0]
    # Stronger than per-path rules: `state/` and `inbox/` are ignored wholesale
    # (2026-10-20), so the real assertion is that nothing under them is tracked.
    # Per-file rules had failed three separate times — each miss handed another
    # session's verbatim text to the next `git add -A`.
    tracked = run(["git", "ls-files", "state", "inbox"]).stdout.strip()
    leaked += [f"tracked: {line}" for line in tracked.splitlines() if line.strip()]
    return (not leaked), ("not ignored: " + ", ".join(leaked)) if leaked else "spool + state files ignored"


def check_private_not_tracked() -> tuple[bool, str]:
    """AGENTS.md §5: nothing under .private/ may ever be committed."""
    p = run(["git", "ls-files", ".private"])
    leaked = [f for f in p.stdout.splitlines() if os.path.basename(f) != "README.md"]
    ignored = run(["git", "check-ignore", "-q", ".private/probe"]).returncode == 0
    problems = []
    if leaked:
        problems.append("tracked: " + ", ".join(leaked[:5]))
    if not ignored:
        problems.append(".private is not gitignored")
    return (not problems), ("; ".join(problems) if problems else ".private ignored, nothing tracked")


def check_event_logs() -> tuple[bool, str]:
    """inbox/*.jsonl must stay parseable: scan.py and inbox.py append to them."""
    bad = []
    n = 0
    for dirpath, _, filenames in os.walk(os.path.join(ROOT, "inbox")):
        for fn in filenames:
            if not fn.endswith(".jsonl"):
                continue
            path = os.path.join(dirpath, fn)
            with open(path, encoding="utf-8", errors="ignore") as fh:
                for i, line in enumerate(fh, 1):
                    line = line.strip()
                    if not line:
                        continue
                    n += 1
                    try:
                        json.loads(line)
                    except Exception as exc:
                        bad.append(f"{os.path.relpath(path, ROOT)}:{i} {exc}")
    return (not bad), ("; ".join(bad[:3]) if bad else f"{n} events parse")


def check_owns_worktree() -> tuple[bool, str]:
    """Work must happen in .worktrees/<name>, never in the main checkout's tracked tree."""
    out = run(["git", "rev-parse", "--path-format=absolute", "--show-toplevel"]).stdout.strip()
    wt = "/.worktrees/" in out
    return True, f"{out} ({'worktree' if wt else 'main checkout — write only at turn end'})"


def check_no_local_identity() -> tuple[bool, str]:
    """No tracked file may name a home directory or a real launchd label.

    2026-10-18 (user: 「清理仓库中涉及本地信息或者不通用的部分」): the repo used to
    spell `/Users/<name>` in scripts, docs, prompts *and* records, and a launchd
    label that carried the account name. A clone then meant nothing anywhere else,
    and every commit carried one person's home directory.

    The rule that replaced it: **mechanism in git, instance facts in bin/config.json
    (`${WATCH}` for paths) or the environment.** Records keep the *shape* of what
    happened — `~/…`, `com.<user>.session-watch` — which is why placeholders are
    written rather than the lines being deleted: they are evidence, not config.

    **Deliberately host-independent.** The first version also failed on the
    current `$HOME` basename, which read as "the account name leaked" and was fine
    on this Mac — and then failed the PR on GitHub's runner, where the account is
    `runner` and two records legitimately say "shared CI runner". A check whose
    verdict depends on who runs it is not a check, so the rule is absolute paths
    plus a label that is not the placeholder: both mean the same thing on every
    host.
    """
    patterns = [(r"/Users/[A-Za-z0-9._-]+", "home path"),
                (r"/home/[A-Za-z0-9._-]+", "home path"),
                (r"com\.[A-Za-z0-9_-]+\.session-watch", "real launchd label")]
    files = run(["git", "ls-files"]).stdout.splitlines()
    hits = []
    for name in files:
        try:
            with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
                text = fh.read()
        except (UnicodeDecodeError, OSError):
            continue
        for pat, what in patterns:
            m = re.search(pat, text)
            if m:
                hits.append(f"{name}:{text[:m.start()].count(chr(10)) + 1} {what} {m.group(0)}")
                break
    return (not hits), ("; ".join(hits[:5]) if hits
                        else f"{len(files)} tracked files carry no home path or real label")


def check_instance_state_untracked() -> tuple[bool, str]:
    """Workspace-local state stays out of git — the `FUTURE.md` rule.

    `FUTURE.md` / `.future/memory/` are this deployment's knowledge store (framework
    knowledge lives in AGENTS.md + docs/; everything machine-specific lives there).
    They stay on disk and out of git. The same class:
    the goal control plane's runtime (absolute cwd, per-turn events, 0-byte lock
    files), the snapshot `bin/state_snapshot.py` rewrites every turn, and the
    one-off local backups. **All of them stay on disk and keep working**; none of
    them belong in history, where they only add per-turn diff and machine facts.
    """
    probes = [".future/goal/registry.json", ".future/memory/anything.md", "FUTURE.md",
              "state/SNAPSHOT.md", "state/first_wake_verified",
              "state/task-daily-prompt.original.md",
              "state/tasks-zombie-runs-backup-2026.txt"]
    tracked = set(run(["git", "ls-files"]).stdout.splitlines())
    problems = [f"tracked: {p}" for p in probes if p in tracked]
    problems += [f"not ignored: {p}" for p in probes
                 if run(["git", "check-ignore", "-q", p]).returncode != 0]
    return (not problems), ("; ".join(problems) if problems
                            else "instance state (goal runtime, snapshot, local backups) untracked")


def check_toolchain_not_hardcoded() -> tuple[bool, str]:
    """`future` / `python3` are discovered, not spelled per machine.

    Twelve scripts used to open with the same Homebrew path. That ran on exactly
    one kind of Mac and put a machine fact in every file; discovery now lives in
    `bin/toolpath.py`, which is the only place allowed to name candidate prefixes.
    The shell entry points may list them only inside their `for d in …` fallback.
    """
    bad = []
    bin_dir = os.path.join(ROOT, "bin")
    # toolpath.py owns the candidate list; this check spells the pattern it looks for.
    exempt = {"toolpath.py", "selfcheck.py"}
    for name in sorted(os.listdir(bin_dir)):
        if name in exempt or not name.endswith((".py", ".sh")):
            continue
        try:
            with open(os.path.join(bin_dir, name), encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for i, line in enumerate(lines, 1):
            if "/opt/homebrew" not in line and "/usr/local/bin" not in line:
                continue
            if name.endswith(".sh") and "for d in" in line:
                continue
            if name.endswith(".py") and line.lstrip().startswith("#"):
                continue
            bad.append(f"bin/{name}:{i}")
    return (not bad), ("; ".join(bad[:5]) if bad
                       else "toolchain resolved in bin/toolpath.py only")


def check_imports_complete() -> tuple[bool, str]:
    """Every stdlib name a script *uses* is imported — a NameError here is silent.

    Found twice on 2026-10-18 within minutes: `bin/state_snapshot.py` used `sys`
    (added by a mechanical edit) and `bin/guard.py` had used `subprocess` for days
    without importing it. `py_compile` cannot see either, and guard's own
    `except Exception: return (0, 0)` turned its transcript cross-check into a
    permanent zero — a guard that always says "no earlier sends". A check that
    cannot fail again.

    Parsed with `ast`, not grepped: prose in docstrings says "second time." and
    would match `time.`, and code may import inside a function.
    """
    import ast

    mods = {"sys", "os", "json", "re", "time", "subprocess", "shutil", "pathlib",
            "argparse", "sqlite3", "tempfile", "glob", "shlex", "hashlib", "urllib",
            "dataclasses", "typing", "collections", "itertools", "datetime", "io",
            "uuid", "random", "traceback", "signal", "textwrap", "socket", "stat"}
    bad = []
    bin_dir = os.path.join(ROOT, "bin")
    for name in sorted(os.listdir(bin_dir)):
        if not name.endswith(".py"):
            continue
        path = os.path.join(bin_dir, name)
        try:
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=name)
        except SyntaxError:
            continue  # py_compile already reports it
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {(a.asname or a.name).split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported |= {a.asname or a.name for a in node.names}
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in mods}
        missing = used - imported
        if missing:
            bad.append(f"bin/{name}: {','.join(sorted(missing))}")
    return (not bad), ("; ".join(bad[:6]) if bad else "every used stdlib name is imported")


def upstream() -> str:
    """`<owner>/<repo>` of this checkout's origin, or a match-nothing string.

    It used to be written out literally, which made the probe *this machine's*
    rule rather than a rule: another deployment would inherit a check that can
    only ever pass here, and a renamed repo would silently stop being probed.
    Reading it from git keeps the assertion ("no tracked file names the upstream")
    while the name itself stays an instance fact.
    """
    out = run(["git", "config", "--get", "remote.origin.url"]).stdout.strip()
    m = re.search(r"[:/]([^/:]+/[^/:]+?)(?:\.git)?$", out)
    return m.group(1) if m else r"(?!)"


def check_unwired_selftests() -> tuple[bool, str]:
    """Every `bin/selftest_*.py` must be reachable from a gate — otherwise it is a file.

    `bin/selftest_scan_transient.py` passed by hand for weeks while nothing ran it: the
    judgement it pins (`transient_failure`, the only thing that decides whether a failed
    run is news or a retried blip) could regress to `high` on every network hiccup and
    `selfcheck` would still say 0 failures. A check that never executes is the same shape
    as the empty-artefact bug elsewhere in this repo — the validator sees an empty input
    and reports "fine".

    Reachable means the filename appears in `bin/selfcheck.py` (which CI runs) or in
    `bin/dispatch.py` / `bin/trigger.py` (each wired via its own `--selftest`).
    """
    gate_files = ["bin/selfcheck.py", "bin/dispatch.py", "bin/trigger.py"]
    gate_src = ""
    for rel in gate_files:
        path = os.path.join(ROOT, rel)
        if os.path.isfile(path):
            gate_src += open(path, encoding="utf-8").read()
    bin_dir = os.path.join(ROOT, "bin")
    unwired = []
    for name in sorted(os.listdir(bin_dir)):
        if not (name.startswith("selftest_") and name.endswith(".py")):
            continue
        if name not in gate_src:
            unwired.append(name)
    return (not unwired), ("; ".join(unwired[:5]) if unwired
                           else f"all {len([n for n in os.listdir(bin_dir) if n.startswith('selftest_')])} selftests are run by a gate")


def check_docs_are_framework_only() -> tuple[bool, str]:
    """`AGENTS.md` and `docs/` describe the framework, not this deployment.

    The split (user request): anything that is only true of one machine, one user or
    one incident lives in `.future/memory/` behind the `FUTURE.md` index; the files
    a *different* deployment would also read must stay free of it. What that means in
    practice is mechanical: no dated provenance (`2026-10-18 …`), no upstream repo
    name, no absolute home path. Placeholders (`<名>`, `~/…`) are fine — the rule
    itself has to say `/Users/<名>` to be a rule.
    """
    names = ["AGENTS.md"] + sorted(
        os.path.join(rel, f) for rel, _, fs in os.walk(os.path.join(ROOT, "docs"))
        for f in fs if f.endswith(".md"))
    problems = []
    for rel in names:
        path = os.path.join(ROOT, rel)
        try:
            text = open(path, encoding="utf-8").read()
        except OSError:
            continue
        for pattern, what in ((r"20\d\d-\d\d-\d\d", "dated provenance"),
                              (re.escape(upstream()), "upstream repo name")):
            if re.search(pattern, text):
                problems.append(f"{rel}: {what}")
    return (not problems), ("; ".join(problems[:6]) if problems
                            else "AGENTS.md + docs/ carry no dated provenance")


def check_store_selftest() -> tuple[bool, str]:
    """The SQLite store keeps the four properties the migration is trusted on.

    `bin/selftest_store.py` is where they live: dedupe equivalence against the
    file-based `emitted` window, 20 `kill -9` kills mid-transaction, three concurrent
    writers with zero `database is locked`, and a measured write per scan that is
    O(rows changed). A store that looks like it writes but silently does not is the
    same failure class as the scanner that kept logging and scanned nothing.
    """
    p = run([sys.executable, os.path.join(ROOT, "bin", "selftest_store.py")])
    lines = (p.stdout or "").strip().splitlines()
    fails = [line for line in lines if line.startswith("FAIL")]
    # On a red run, the failing assertion's own message is the useful part — the
    # summary line only says which section failed.
    detail = ("; ".join(fails[:3]) if fails
              else (lines[-1] if lines else f"exit {p.returncode}"))
    return p.returncode == 0, detail


def check_store_consistency() -> tuple[bool, str]:
    """No write may reach a legacy file without also reaching the database.

    While every module dual-writes (store first, file second) the reverse — the store
    having a row the file does not — is the normal sub-millisecond window, so only a
    *lost* write fails here. A row whose body drifted is reported by name but does not
    fail this gate (see `store.diff_trees`: the store keeps the older text, which is a
    reconciliation, not a mirror failure). The comparison runs against the deployment
    checkout, not this worktree: `state/` is untracked, so a worktree never holds the
    live files.
    """
    out = run(["git", "worktree", "list", "--porcelain"]).stdout
    roots = [line.split(" ", 1)[1].strip() for line in out.splitlines()
             if line.startswith("worktree ")]
    root = roots[0] if roots else ROOT
    db = os.path.join(root, "state", "supervisor.db")
    if not os.path.exists(db):
        return True, f"no live database under {root} (step 1 only on this host)"
    p = run([sys.executable, os.path.join(ROOT, "bin", "store.py"),
             "--check-consistency", "--no-lost", "--root", root, "--db", db])
    lines = [line.strip() for line in (p.stdout or "").strip().splitlines() if line.strip()]
    if not lines:
        return p.returncode == 0, f"exit {p.returncode}"
    # `store.py` now names every lost/drifted row on its own line. Compressing them
    # into the one-line table keeps the names (which is the point) but stops a bad
    # run from pushing the other 40 results off the screen.
    detail = " | ".join(lines[:4])
    if len(lines) > 4:
        detail += f" (+{len(lines) - 4} more)"
    return p.returncode == 0, detail


def check_doc_links() -> tuple[bool, str]:
    """Every relative markdown link in a tracked framework doc must resolve.

    Why: docs/ is the mechanism record — a dangling link sends the reader to a
    dead end and nobody notices, because no checker looked at prose at all.
    Measured 2026-11-18: adding a link to ../nope/missing.md left selfcheck at
    38/0, i.e. the gate was green while the docs were broken.

    Scope is deliberately narrow: relative links in tracked .md files only.
    Skipped on purpose (they are *not* in git by design, so CI cannot see them):
    .future/, .private/, state/, inbox/, journal/, reports/, logs/, and any
    absolute, home-relative or wildcard target. http(s)://, mailto:, futureos:// and bare
    "#anchor" links are out of scope.
    """
    skip_prefixes = (".future/", ".private/", "state/", "inbox/", "journal/", "reports/", "logs/")
    listed = run(["git", "ls-files", "*.md"]).stdout.splitlines()
    link_re = re.compile(r"]\((<[^>]*>|[^)\s]+)")
    bad: list[str] = []
    checked = 0
    for rel in listed:
        if not (rel.startswith("docs/") or rel.startswith("prompts/") or "/" not in rel):
            continue
        # docs/* resolve against their own directory; prompts/* and root files are
        # instructions for an agent whose cwd is the repo root, so those resolve
        # against ROOT (prompts/daily.md writes [docs/git-flow.md](docs/git-flow.md)).
        base = "" if (rel.startswith("prompts/") or "/" not in rel) else os.path.dirname(rel)
        try:
            text = open(os.path.join(ROOT, rel), encoding="utf-8", errors="replace").read()
        except OSError as exc:
            bad.append(f"{rel}: {exc}")
            continue
        for raw in link_re.findall(text):
            target = raw.strip("<>").split("#", 1)[0].strip()
            if not target or target.startswith(("http://", "https://", "mailto:", "futureos://", "#")):
                continue
            if "${" in target or target.startswith(("/", "~")) or "*" in target:
                continue
            norm = os.path.normpath(os.path.join(base, target))
            if norm.startswith(".."):
                bad.append(f"{rel} -> {target} (outside the repo)")
                continue
            if norm.startswith(skip_prefixes):
                continue
            checked += 1
            if not os.path.exists(os.path.join(ROOT, norm)):
                bad.append(f"{rel} -> {target}")
    return (not bad), ("; ".join(bad[:4]) if bad else f"{checked} relative links resolve")


CHECKS = [
    ("python syntax", check_python_syntax),
    ("imports complete", check_imports_complete),
    ("shell syntax", check_shell_syntax),
    ("json", check_json),
    ("store selftest", check_store_selftest),
    ("store consistency", check_store_consistency),
    ("guard selftest", check_guard_selftest),
    ("approvals selftest", check_approvals_selftest),
    ("send guard invocation", check_send_guard_invocation),
    ("relay format", check_relay_format),
    ("scan selftest", check_scan_selftest),
    ("scan transient selftest", check_scan_transient_selftest),
    ("scan structure selftest", check_scan_structure_selftest),
    ("blind stall selftest", check_blind_selftest),
    ("decide selftest", check_decide_selftest),
    ("active-user quiet wiring", check_active_user_quiet),
    ("self-declared idle wiring", check_idle_declared_wiring),
    ("inbox fold selftest", check_inbox_selftest),
    ("prompt split", check_prompt_split),
    ("notice/directives selftest", check_notice_selftest),
    ("taskruns selftest", check_taskruns_selftest),
    ("balance-log selftest", check_balance_log_selftest),
    ("service probe selftest", check_service_probe_selftest),
    ("send selftest", check_send_selftest),
    ("dispatch selftest", check_dispatch_selftest),
    ("trigger selftest", check_trigger_selftest),
    ("roll selftest", check_roll_selftest),
    ("lock selftest", check_lock_selftest),
    ("rescue selftest", check_rescue_selftest),
    ("prune selftest", check_prune_selftest),
    ("liveness selftest", check_liveness_selftest),
    ("ensure-append selftest", check_ensure_append_selftest),
    ("memlint selftest", check_memlint_selftest),
    ("no secrets in tracked files", check_no_secrets),
    ("private dir ignored", check_private_not_tracked),
    ("runtime files ignored", check_runtime_files_ignored),
    ("no local identity in tracked files", check_no_local_identity),
    ("instance state untracked", check_instance_state_untracked),
    ("toolchain not hardcoded", check_toolchain_not_hardcoded),
    ("docs are framework-only", check_docs_are_framework_only),
    ("event logs parse", check_event_logs),
    ("selftests wired to a gate", check_unwired_selftests),
    ("doc links resolve", check_doc_links),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="skip the slow checks")
    args = ap.parse_args()
    print(f"selfcheck @ {ROOT}")
    results = [check(name, fn) for name, fn in CHECKS]
    if not args.quick:
        check("own worktree", check_owns_worktree)
    failed = results.count(False)
    print(f"checks={len(results)} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())