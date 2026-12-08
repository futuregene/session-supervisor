#!/usr/bin/env python3
"""The supervisor's hot state and ledgers, in one SQLite database.

Why this exists: every 30 s `bin/scan.py` read and rewrote *all* of `state/state.json`
(626 KB, 2738 sessions) and `bin/approvals.py` rewrote `state/approval-cache.json`
(177 KB, 1702 sessions), i.e. ~1.7 GB/day of rewriting to record that almost nothing
changed. The ledgers were the same shape at a smaller scale (`inbox/handled.jsonl`
3392 rows, `state/wakes.jsonl` 1130, `state/sent.jsonl` 416, `state/dispatch.jsonl`
120). This module gives those three roles — per-session hot state, the event ledger
(pending + handled, one table), and the append-only ledgers — a store whose write
cost is O(rows that actually changed).

What is deliberately **not** in here: `journal/`, `reports/`, `.future/memory/`,
`logs/`. Those are read by people, grepped, and quoted as evidence; they stay plain
text. The split is "machine bookkeeping → database, human record → text".

The migration is in three independently revertible steps (see `docs/state-store.md`):

  1. this file, additive: `--from-json` imports today's files, `--export-json`
     writes them back in exactly today's formats. Nothing calls it yet.
  2. dual-write per module (`scan`, `inbox`, `approvals`, `dispatch`, `taskruns`,
     `decide`, `sent`): the module keeps writing its legacy file, and mirrors the
     same write here first. A mirror failure is logged and never changes the
     caller's result — the legacy path stays authoritative, so the scanner cannot
     stop because of this.
  3. stop the legacy writes per module (`--disable <module>` is the kill switch for
     every step), and `--export-json` remains the way back to the file layout.

Every mirror is gated twice: by the module switch in `state/store-mode.json`, and by
the target path — a selftest writing into a temp directory never touches the live
database, without having to know this module exists.

  store.py --from-json [--root DIR] [--db PATH]     import today's files
  store.py --export-json DIR [--db PATH] [--root DIR]
  store.py stat [--root DIR]
  store.py --check-consistency [--root DIR]         live DB vs live files
  store.py --retain [--days N] [--dry-run]          trim old event payloads
  store.py --compact                                reclaim the space afterwards
  store.py --probe approval_ledger                  is that table actually wired
  store.py --selftest                               fixture round-trip (CI-safe)
  store.py --disable scan,inbox | --enable scan     the per-module switch
  store.py modules                                  what is currently on

Retention and durability are part of the contract, not afterthoughts:

* `events` is the only table that grows without bound (one row per inbox event).
  Its row carries the scanner's `detail`, which for `awaiting_user` includes up to
  1500 characters of another session's own text. Rows older than `--retain --days`
  (default 30) keep their identity — id, kind, priority, session, timestamps, fold
  link — and a small `detail` summary; the full text stays in `inbox/handled.jsonl`,
  which is never rewritten. `--export-json` therefore reproduces whichever shape the
  store holds, and the consistency check accepts a slimmed row as present.
* `synchronous=NORMAL` under WAL means a commit survives a process crash (`kill -9`,
  which the selftest does 20 times) without an fsync; an OS crash can lose the last
  commits, which is exactly what the old `os.replace` of a whole JSON file also
  allowed. The WAL is folded back and removed when the last connection closes, which
  for this facility is every process exit (scan, approval cycle, wake turn) — that is
  why `-wal` is normally absent, not because checkpointing is disabled. The 1000-page
  autocheckpoint is still in force for a long-lived connection.
* `PRAGMA optimize` runs at exit (through `atexit`), which is the documented place
  for it with short-lived connections; `--compact` is the one-off `VACUUM` for a
  database that already exists, and new databases are created with
  `auto_vacuum=INCREMENTAL` so later retention runs can be reclaimed cheaply.
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import atomicio  # noqa: E402  (bin/ is on sys.path)
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager

WATCH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(WATCH, "state", "supervisor.db")
MODE_PATH = os.path.join(WATCH, "state", "store-mode.json")
FAIL_LOG = os.path.join(WATCH, "logs", "store.log")

SCHEMA_VERSION = 1

# One name per legacy file, and the only place the layout is written down. Export
# reproduces these paths under the output directory; `--from-json` reads them under
# the root. Keeping the list in one place is what makes "the database can always be
# turned back into these files" checkable instead of aspirational.
LEGACY = {
    "state": "state/state.json",
    "health": "state/health.json",
    "pending": "inbox/pending.jsonl",
    "handled": "inbox/handled.jsonl",
    "approval_cache": "state/approval-cache.json",
    "approval_ledger": "state/approvals.jsonl",
    "dispatch": "state/dispatch.jsonl",
    "sent": "state/sent.jsonl",
    "wakes": "state/wakes.jsonl",
    "taskruns": "state/taskruns.json",
}

# Which module owns which writes. Turn one off and only that module goes back to
# files-only; the rest keep mirroring. Default: on (step 2 shipped enabled).
MODULES = ("scan", "inbox", "approvals", "dispatch", "taskruns", "decide", "sent")

# How many per-session dedupe keys are remembered. This is `scan.py`'s `del seen[:-25]`
# written down once: the store must not silently widen the window, or an event that
# the file-based logic would legitimately re-emit would be suppressed instead — a
# behaviour change that no consistency check would catch.
EVENT_KEY_WINDOW = 25

# How many health rows to keep. 288 × 30 s = 24 h of scan history, which is the span
# the "why did the scan go blind" question is asked over (incident-9: 18.4 h).
HEALTH_KEEP = 288


# --------------------------------------------------------------------- plumbing


def _now_ms() -> int:
    return int(time.time() * 1000)


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _read_jsonl(path):
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    # A torn line is one lost row, never a lost file: the same
                    # tolerance the file readers have, so export does not become
                    # stricter than the code it is replacing.
                    continue
    except OSError:
        pass
    return rows


def _write_json(path, obj, indent=1, sort_keys=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = atomicio.unique_tmp(path)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=indent, sort_keys=sort_keys)
    os.replace(tmp, path)


def _write_jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = atomicio.unique_tmp(path)
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _dumps(obj):
    """One canonical spelling of a JSON value, for "did this row change" comparisons."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def connect(path=None, create=True):
    """Open the store with the pragmas a second writer needs to not fail.

    `journal_mode=WAL` lets the 30 s scanner and a wake turn read while the other
    writes; `busy_timeout=5000` makes one attempt at the write lock wait instead of
    failing (`tx()` retries those attempts until `LOCK_WAIT_SECONDS`, because a
    single attempt is not a bound on how long a legitimate holder takes) — the
    failure this is all for is a scan that quietly stops landing its state. `synchronous=NORMAL` is the documented pairing with WAL: it
    survives a process crash (`kill -9`, which is the case measured here) and only
    risks the last commits on an OS crash, which is the trade the old `os.replace`
    of a whole JSON file already made (it never fsynced either).
    """
    path = os.fspath(path or DB_PATH)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    if create:
        # `auto_vacuum` can only be chosen while the database is empty, so this is
        # the one moment to do it: without it, the space a retention run frees stays
        # in the file and only a full `VACUUM` can give it back.
        try:
            if conn.execute("PRAGMA page_count").fetchone()[0] <= 1:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        except sqlite3.Error:
            pass
        ensure_schema(conn)
    return conn


#: How long one writer keeps trying to take the write lock before it gives up.
#:
#: `busy_timeout = 5000` (set in `connect`) is the wait for *one* attempt. It is not
#: a bound on how long a legitimate holder can take, and the one-time import is the
#: proof: seeding the store from the live files is 16,636 statements / 20 MB, measured
#: at 0.27 s on an idle disk and **19.35 s** while the machine was doing heavy I/O.
#: When the cap expired the other two modules' `BEGIN IMMEDIATE` raised
#: `database is locked`, `mirror()` swallowed it (the file was still written), and the
#: database silently drifted from the legacy files — the exact failure the store
#: migration is not allowed to have (`logs/store.log`, 2026-12-03 05:57:51).
#:
#: So the wait is retried until this deadline, which is 3× the worst hold measured.
#: It stays a deadline on purpose: a writer stuck behind a truly hung holder must
#: fail loudly (and leave a `mirror failed` line) rather than hang a scan forever.
LOCK_WAIT_SECONDS = 60.0


def _lock_error(exc):
    """True for SQLITE_BUSY / SQLITE_LOCKED raised because someone else writes."""
    return isinstance(exc, sqlite3.OperationalError) and "lock" in str(exc).lower()


@contextmanager
def tx(conn):
    """One write transaction that waits instead of failing when another writer holds it.

    `BEGIN IMMEDIATE` takes the write lock up front. With a deferred transaction the
    same work fails immediately with SQLITE_BUSY if another connection got there
    first and the transaction has to upgrade its lock — which is exactly how
    `busy_timeout` ends up looking useless under concurrency.

    `BEGIN IMMEDIATE` is retried, not issued once: `busy_timeout` bounds a single
    attempt at 5 s, and a holder can legitimately take longer (see
    `LOCK_WAIT_SECONDS`). Retrying is what makes "waits instead of failing" true.
    Nothing has run before the lock is taken, so a retry cannot repeat work.
    """
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as exc:
            if not _lock_error(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)  # each attempt already blocked for `busy_timeout`
    try:
        yield conn
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def _write_block(conn, in_tx=False):
    """One write transaction, or the one the caller already opened."""
    if in_tx:
        yield conn
        return
    with tx(conn):
        yield conn


def is_live(path, name, root=None):
    """True when `path` is this deployment's own file for `name`.

    This is what keeps a selftest writing into a temp directory from also writing
    the live database: the module passes the path it is about to write, and the
    mirror happens only when that path *is* the live one. No selftest had to learn
    about this module for that to hold.
    """
    try:
        want = paths(root)[name]
    except KeyError:
        return False
    return path is not None and _norm(path) == _norm(want)


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- Per-session hot state, one row per session. The JSON is the session's record
-- verbatim, so nothing in this migration has to interpret it: `sig`, `emitted`,
-- `lastOrdinal`, `pendingNew`, whatever a later scan adds, round-trips as-is.
CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY,
  last_upd_ms INTEGER NOT NULL DEFAULT 0,
  state_json TEXT NOT NULL);

-- The event ledger: pending and handled in one table, told apart by `state`.
-- `id` is NOT unique on purpose — measured on the live inbox, 3392 handled rows
-- carry 3 duplicated ids (a task_review id that repeated across polls), so making
-- it a primary key would silently drop rows on import.
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL,
  kind TEXT NOT NULL,
  priority TEXT NOT NULL,
  session_id TEXT,
  emitted_ms INTEGER NOT NULL DEFAULT 0,
  handled_ms INTEGER,
  handled_seq INTEGER,
  state TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}',
  row_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_by_state ON events(state, emitted_ms);
CREATE INDEX IF NOT EXISTS events_by_id ON events(id);

-- Dedupe: one row per emitted key, bounded per session to the same window the
-- file-based `emitted` list uses (EVENT_KEY_WINDOW).
CREATE TABLE IF NOT EXISTS event_keys(
  key TEXT NOT NULL,
  session_id TEXT NOT NULL,
  kind TEXT,
  seq INTEGER NOT NULL,
  PRIMARY KEY (session_id, key));
CREATE INDEX IF NOT EXISTS event_keys_by_session ON event_keys(session_id, seq);

CREATE TABLE IF NOT EXISTS approvals(
  key TEXT PRIMARY KEY,
  ts REAL NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS approval_ledger(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL DEFAULT 0,
  session_id TEXT,
  request_id TEXT,
  action TEXT,
  row_json TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS dispatch(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  session TEXT,
  ts TEXT,
  closed INTEGER NOT NULL DEFAULT 0,
  row_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS dispatch_by_session ON dispatch(session);

CREATE TABLE IF NOT EXISTS sent(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL DEFAULT 0,
  session_id TEXT,
  row_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS sent_by_ts ON sent(ts);

CREATE TABLE IF NOT EXISTS wakes(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL DEFAULT 0,
  reason TEXT,
  pending INTEGER,
  high_medium INTEGER,
  row_json TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS task_review(
  task_id TEXT PRIMARY KEY,
  last_reviewed_ms INTEGER NOT NULL DEFAULT 0,
  seen_runs INTEGER NOT NULL DEFAULT 0,
  state_json TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS health(
  ts REAL PRIMARY KEY,
  ok INTEGER,
  detail_json TEXT NOT NULL);
"""


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        with tx(conn):
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                         (str(SCHEMA_VERSION),))


def paths(root=None):
    root = root or WATCH
    return {name: os.path.join(root, rel) for name, rel in LEGACY.items()}


def _norm(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


# ------------------------------------------------------------------- import


def import_from_files(conn, root=None, log=None, in_tx=False):
    """Load every legacy file into the store. Returns per-file row counts.

    Idempotent in the sense that matters for a rollout: it is called once, inside the
    transaction that marks the store seeded, so two processes racing to seed cannot
    both import (the second sees the marker and returns).
    """
    root = root or WATCH
    p = paths(root)
    counts = {}

    with _write_block(conn, in_tx):
        # --- per-session hot state + the small top-level keys
        state = _load_json(p["state"], None)
        if isinstance(state, dict):
            sessions = state.get("sessions") or {}
            for sid, rec in sessions.items():
                conn.execute(
                    "INSERT OR REPLACE INTO sessions(id, last_upd_ms, state_json) VALUES(?,?,?)",
                    (sid, int((rec or {}).get("lastUpdMs") or 0), _dumps(rec)))
                keys = (rec or {}).get("emitted") or []
                keep = list(keys)[-EVENT_KEY_WINDOW:]
                for i, key in enumerate(keep):
                    conn.execute(
                        "INSERT OR REPLACE INTO event_keys(key, session_id, kind, seq) "
                        "VALUES(?,?,?,?)",
                        (str(key), sid, str(key).split("|", 1)[0], i))
            counts["sessions"] = len(sessions)
            for key, value in state.items():
                if key == "sessions":
                    continue
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)",
                             ("state." + key, _dumps(value)))
            counts["state_keys"] = len(state) - (1 if "sessions" in state else 0)

        # --- pending before handled, so a pending row keeps the lower seq
        pending = _read_jsonl(p["pending"])
        for ev in pending:
            _insert_event(conn, ev, state="pending")
        counts["pending"] = len(pending)

        handled = _read_jsonl(p["handled"])
        for i, ev in enumerate(handled, 1):
            _insert_event(conn, ev, state="handled", handled_seq=i)
        counts["handled"] = len(handled)

        # --- health: only the latest snapshot survives in the file; one row here
        health = _load_json(p["health"], None)
        if isinstance(health, dict):
            conn.execute("INSERT OR REPLACE INTO health(ts, ok, detail_json) VALUES(?,?,?)",
                         (float(health.get("ts") or 0), int(bool(health.get("ok"))),
                          _dumps(health)))
            counts["health"] = 1

        cache = _load_json(p["approval_cache"], None)
        if isinstance(cache, dict):
            for key, value in cache.items():
                ts = float((value or {}).get("checkedAt") or 0) if isinstance(value, dict) else 0.0
                conn.execute("INSERT OR REPLACE INTO approvals(key, ts, payload_json) VALUES(?,?,?)",
                             (key, ts, _dumps(value)))
            counts["approvals"] = len(cache)

        ledger = _read_jsonl(p["approval_ledger"])
        for row in ledger:
            conn.execute(
                "INSERT INTO approval_ledger(ts, session_id, request_id, action, row_json) "
                "VALUES(?,?,?,?,?)",
                (float(row.get("ts") or 0), row.get("sessionId"), row.get("requestId"),
                 row.get("action"), _dumps(row)))
        counts["approval_ledger"] = len(ledger)

        dispatch = _read_jsonl(p["dispatch"])
        for row in dispatch:
            conn.execute("INSERT INTO dispatch(session, ts, closed, row_json) VALUES(?,?,?,?)",
                         (row.get("session"), row.get("ts"), int(bool(row.get("closed"))),
                          _dumps(row)))
        counts["dispatch"] = len(dispatch)

        sent = _read_jsonl(p["sent"])
        for row in sent:
            conn.execute("INSERT INTO sent(ts, session_id, row_json) VALUES(?,?,?)",
                         (float(row.get("ts") or 0), row.get("sessionId"), _dumps(row)))
        counts["sent"] = len(sent)

        wakes = _read_jsonl(p["wakes"])
        for row in wakes:
            conn.execute(
                "INSERT INTO wakes(ts, reason, pending, high_medium, row_json) VALUES(?,?,?,?,?)",
                (float(row.get("ts") or 0), row.get("reason"),
                 _int_or_none(row.get("pending")), _int_or_none(row.get("highMedium")),
                 _dumps(row)))
        counts["wakes"] = len(wakes)

        taskruns = _load_json(p["taskruns"], None)
        if isinstance(taskruns, dict):
            tasks = taskruns.get("tasks") or {}
            for tid, rec in tasks.items():
                rec = rec or {}
                conn.execute(
                    "INSERT OR REPLACE INTO task_review(task_id, last_reviewed_ms, seen_runs, "
                    "state_json) VALUES(?,?,?,?)",
                    (tid, int(rec.get("lastReviewMs") or 0),
                     int(rec.get("runsSinceReview") or 0), _dumps(rec)))
            counts["tasks"] = len(tasks)
            for key in ("lastPollMs", "lastError"):
                if key in taskruns:
                    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)",
                                 ("taskruns." + key, _dumps(taskruns[key])))
        if log:
            log(f"imported {counts}")
    return counts


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


#: The fields a slimmed event keeps: who/what/when, and the fold link. `detail` is
#: the only thing the retention policy drops, because it is the only part that is
#: large, session-private text rather than an index key.
#: What a slimmed event keeps. `sessionName` and `summary` are here because the wake
#: card's `TRIAGE_FIELDS` are exactly `id/kind/priority/sessionId/sessionName/summary`:
#: dropping them would leave the card reading `None` for every slimmed event.
SLIM_FIELDS = ("id", "kind", "priority", "sessionId", "sessionName", "summary",
               "detectedAtMs", "emittedAtMs", "handledAtMs", "foldedInto", "foldedReason",
               "model", "cwd")

#: The detail fields worth keeping after the text is gone: they say what the event
#: *was*, which is what a later reader greps for (`task_id`, `runId`, `questionLike`).
SUMMARY_FIELDS = ("questionLike", "lastAssistantOrdinal", "task_id", "taskId", "runId",
                  "action_class", "thread_key", "failedRuns", "stalledMs", "lastRunStatus",
                  "transient", "runsSinceReview", "dueReason", "digest", "cwd", "source")


def event_summary(detail):
    """The index-shaped part of an event's detail, without the prose."""
    detail = detail or {}
    return {k: detail[k] for k in SUMMARY_FIELDS if k in detail}


def slim_event(row):
    """The retention shape of one event row (see SLIM_FIELDS).

    `_slim` is in the row on purpose: `inbox/handled.jsonl` is an audit log, and a
    reader who finds a row without `lastAssistantText` must be able to tell "the
    policy dropped it" from "the producer never wrote it".
    """
    out = {k: row[k] for k in SLIM_FIELDS if k in row}
    out["detail"] = event_summary(row.get("detail"))
    out["_slim"] = True
    return out


def _insert_event(conn, ev, state, handled_seq=None):
    conn.execute(
        "INSERT INTO events(id, kind, priority, session_id, emitted_ms, handled_ms, "
        "handled_seq, state, detail_json, row_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (str(ev.get("id") or ""), str(ev.get("kind") or ""), str(ev.get("priority") or ""),
         ev.get("sessionId"), int(ev.get("detectedAtMs") or ev.get("emittedAtMs") or 0),
         _int_or_none(ev.get("handledAtMs")), handled_seq, state,
         # The summary, not the full detail: `row_json` already carries the entire
         # event including its detail, and storing the prose twice was 72% of the
         # `detail_json` bytes for nothing (nothing reads this column; it exists so a
         # query can filter on detail fields without parsing the whole row).
         _dumps(event_summary(ev.get("detail"))), _dumps(ev)))


# ------------------------------------------------------------------- export


def export_to_files(conn, out_root):
    """Write the store back out in today's file formats. The revert path.

    Read-only with respect to the database: `--export-json` must never be the thing
    that loses data, so it only ever SELECTs.
    """
    p = paths(out_root)
    counts = {}

    # --- state.json: sessions rebuilt from rows, everything else from meta
    state = {}
    sessions = {}
    for row in conn.execute("SELECT id, state_json FROM sessions ORDER BY id"):
        sessions[row["id"]] = json.loads(row["state_json"])
    for row in conn.execute("SELECT key, value FROM meta WHERE key LIKE 'state.%'"):
        state[row["key"][len("state."):]] = json.loads(row["value"])
    state["sessions"] = sessions
    _write_json(p["state"], state)
    counts["sessions"] = len(sessions)

    pending = [json.loads(r["row_json"]) for r in conn.execute(
        "SELECT row_json FROM events WHERE state='pending' ORDER BY seq")]
    _write_jsonl(p["pending"], pending)
    counts["pending"] = len(pending)

    handled = [json.loads(r["row_json"]) for r in conn.execute(
        "SELECT row_json FROM events WHERE state='handled' "
        "ORDER BY COALESCE(handled_seq, 9223372036854775807), seq")]
    _write_jsonl(p["handled"], handled)
    counts["handled"] = len(handled)

    health = conn.execute("SELECT detail_json FROM health ORDER BY ts DESC LIMIT 1").fetchone()
    _write_json(p["health"], json.loads(health["detail_json"]) if health
                else {"ts": 0, "ok": False, "error": "no health rows in the store"})
    counts["health"] = 1 if health else 0

    cache = {r["key"]: json.loads(r["payload_json"])
             for r in conn.execute("SELECT key, payload_json FROM approvals")}
    _write_json(p["approval_cache"], cache, indent=None, sort_keys=True)
    counts["approvals"] = len(cache)

    _write_jsonl(p["approval_ledger"], [json.loads(r["row_json"]) for r in conn.execute(
        "SELECT row_json FROM approval_ledger ORDER BY seq")])

    _write_jsonl(p["dispatch"], [json.loads(r["row_json"]) for r in conn.execute(
        "SELECT row_json FROM dispatch ORDER BY seq")])

    _write_jsonl(p["sent"], [json.loads(r["row_json"]) for r in conn.execute(
        "SELECT row_json FROM sent ORDER BY seq")])

    _write_jsonl(p["wakes"], [json.loads(r["row_json"]) for r in conn.execute(
        "SELECT row_json FROM wakes ORDER BY seq")])

    taskruns = {"tasks": {r["task_id"]: json.loads(r["state_json"])
                          for r in conn.execute("SELECT task_id, state_json FROM task_review")}}
    for row in conn.execute("SELECT key, value FROM meta WHERE key LIKE 'taskruns.%'"):
        taskruns[row["key"][len("taskruns."):]] = json.loads(row["value"])
    _write_json(p["taskruns"], taskruns)
    counts["tasks"] = len(taskruns["tasks"])
    return counts


# ------------------------------------------------------- semantic comparison


def _json_equal(a, b):
    return _load_json(a, None) == _load_json(b, None)


def _jsonl_equal(a, b):
    """Ordered comparison for a log whose order is part of its meaning.

    `handled.jsonl` is exported in *handling* order, not event-id order, and the
    import assigns `handled_seq` from the file's line number, so this can be strict.
    """
    return _read_jsonl(a) == _read_jsonl(b)


def snapshot_files(root, dest):
    """Copy the legacy files, so the comparison reads the files *before* the database.

    The write order is "database first, file second", so this order is the one that
    makes the asymmetric verdict sound: a row already present in our file snapshot
    was written to the database before that file write, and the export happens after
    both, so the database must contain it. Reading the file after the export instead
    would manufacture a false "lost write" whenever a scan landed a poll in between —
    measured on the live deployment: one `taskruns.lastPollMs` was reported missing
    during a poll and the same check was clean a second later.
    """
    for rel in LEGACY.values():
        src = os.path.join(root, rel)
        if not os.path.exists(src):
            continue
        dst = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)


def consistency_diff(root, db):
    """What the live files and the live database disagree about, read in the safe order.

    Returns `diff_trees`' structure, or None when there is no database yet.
    """
    if not os.path.exists(db):
        return None
    files = tempfile.mkdtemp(prefix="store-files-")
    out = tempfile.mkdtemp(prefix="store-db-")
    try:
        snapshot_files(root, files)          # files first (see snapshot_files)
        conn = connect(db)
        try:
            export_to_files(conn, out)
        finally:
            conn.close()
        return diff_trees(files, out)
    finally:
        shutil.rmtree(files, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)


def compare_trees(left_root, right_root):
    """Every legacy file in two trees, compared semantically. Returns problems."""
    lp, rp = paths(left_root), paths(right_root)
    problems = []
    for name in ("state", "health", "approval_cache", "taskruns"):
        if not os.path.exists(lp[name]) and not os.path.exists(rp[name]):
            continue
        if not _json_equal(lp[name], rp[name]):
            problems.append(name)
    for name in ("pending", "handled", "approval_ledger", "dispatch", "sent", "wakes"):
        la, ra = _read_jsonl(lp[name]), _read_jsonl(rp[name])
        if la != ra:
            problems.append(f"{name} ({len(la)} vs {len(ra)} rows)")
    return problems


# ------------------------------------------------ the identity of a legacy row

#: How each legacy log says "this is the same row". One function per file.
#:
#: Identity is what lets the check tell "this row is gone" from "the store kept an
#: older copy of it". There used to be one tuple for every file — `(id, kind,
#: handledAtMs)` — and `dispatch`, `sent` and `wakes` rows carry none of those three
#: fields, so every row of those files landed in the single bucket
#: `(None, None, None)`. `missing`/`extra` then degenerated into "how many rows are
#: left over": one row really lost from the store could be cancelled out by any other
#: row being present, and the check reported *consistent*. Measured 2026-12-01: 334
#: dispatch rows, 1 bucket. That is the failure this whole module exists to catch,
#: inside the checker itself.
#:
#: The rule for a new file: name the fields the writer sets **once, when the row is
#: created**, and never on update. When in doubt pick the *narrower* identity — a
#: false "missing" is read by a human in a minute, while a false green is read by
#: nobody. Two rows that are legitimately distinct must never share an identity, which
#: is why `dispatch` carries `closed`: `append_dispatch` records a tombstone as a
#: second row with the same session/ts/title and only `closed` flipped.
def _ident_event(row):
    if row.get("id"):
        return ("event", row.get("id"), row.get("kind"), row.get("handledAtMs"))
    # Pre-`id` rows still get an identity instead of a shared `None` bucket.
    return ("event-noid", row.get("kind"), row.get("sessionId"),
            row.get("detectedAtMs"), row.get("emittedAtMs"), row.get("handledAtMs"))


def _ident_ledger(row):
    return ("ledger", row.get("ts"), row.get("sessionId"), row.get("requestId"),
            row.get("action"))


def _ident_dispatch(row):
    return ("dispatch", row.get("session"), row.get("ts"), row.get("title"),
            bool(row.get("closed")))


def _ident_sent(row):
    return ("sent", row.get("ts"), row.get("sessionId"))


def _ident_wakes(row):
    return ("wakes", row.get("ts"), row.get("reason"))


def _ident_raw(row):
    """Unknown shape: the row *is* its identity, so any change is a difference.

    Fails closed on purpose. A file nobody wrote an identity for must never be able to
    produce a green verdict by everything collapsing into one bucket.
    """
    return ("raw", _dumps(row))


IDENTITY = {"pending": _ident_event, "handled": _ident_event,
            "approval_ledger": _ident_ledger, "dispatch": _ident_dispatch,
            "sent": _ident_sent, "wakes": _ident_wakes}

#: The narrower key a missing row is explained against ("the store has this session+ts
#: but a different `closed`"). Only used for the explanation, never for the verdict.
CORE = {"pending": lambda r: ("event", r.get("id")) if r.get("id")
        else ("event-noid", r.get("kind"), r.get("sessionId"), r.get("detectedAtMs")),
        "handled": lambda r: ("event", r.get("id")) if r.get("id")
        else ("event-noid", r.get("kind"), r.get("sessionId"), r.get("detectedAtMs")),
        "approval_ledger": _ident_ledger,
        "dispatch": lambda r: ("dispatch", r.get("session"), r.get("ts")),
        "sent": _ident_sent,
        "wakes": lambda r: ("wakes", r.get("ts"))}


def _diff_fields(a, b, limit=6):
    """Which fields two rows disagree on — the answer is what a reader acts on."""
    fields = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
    if len(fields) > limit:
        return fields[:limit] + [f"+{len(fields) - limit} more"]
    return fields


def _drift_note(field_row, store_row, fields):
    """Name the differing fields, with sizes when they are text.

    The sizes are what tell the reader *which* copy is fuller. Neither copy is
    automatically the newer one — a hand edit can shorten as easily as lengthen — so
    the note must not pick a direction on its behalf.
    """
    bits = []
    for f in fields:
        a, b = field_row.get(f), store_row.get(f)
        if isinstance(a, str) and isinstance(b, str):
            bits.append(f"{f} ({len(a)} chars in file, {len(b)} in store)")
        else:
            bits.append(str(f))
    return ", ".join(bits)


def _describe(name, row):
    """Name one row on one line, without depending on a field it may not carry."""
    if name in ("pending", "handled"):
        bits = [row.get("id") or "(no id)", row.get("kind") or "",
                row.get("sessionId") or ""]
        if row.get("handledAtMs") is not None:
            bits.append(f"handledAtMs={row['handledAtMs']}")
        elif row.get("detectedAtMs") is not None:
            bits.append(f"detectedAtMs={row['detectedAtMs']}")
    elif name == "dispatch":
        bits = [row.get("session") or "(no session)", row.get("ts") or "",
                "closed" if row.get("closed") else "open",
                "title=" + repr((row.get("title") or "")[:40])]
    elif name == "sent":
        bits = [row.get("sessionId") or "(no session)", f"ts={row.get('ts')}"]
    elif name == "wakes":
        bits = [f"ts={row.get('ts')}", f"reason={row.get('reason')}"]
    elif name == "approval_ledger":
        bits = [f"ts={row.get('ts')}", row.get("sessionId") or "",
                row.get("requestId") or "", row.get("action") or ""]
    else:
        bits = [_dumps(row)[:80]]
    return " ".join(str(b) for b in bits if b)


def diff_trees(file_root, out_root):
    """What the files have and the database export does not — and the reverse.

    Three questions hide behind "the store and the files agree":

      * **missing** — the file has a row the store does not, *and no row with the same
        identity either*. That is a write that reached the file and not the database
        (or a hand edit of the file), and it is the defect this check exists for.
        Every such row is named individually: a count alone forces the next reader to
        re-derive which row it was, which is exactly the work this check should do.
      * **extra** — the store has a row the file does not. Not a defect: the store is
        the append-only *history* and each legacy file is its *projection*, so extra
        rows are (a) the one-millisecond window of the store-first write order, (b) a
        superseded version of a row the file was later rewritten to hold, (c) the
        retention policy's slimmed copies, (d) rows of a session that `prune` dropped
        from the file, or (e) a store-side double write — the one case here that *is* a
        defect, and the one this direction cannot tell apart from history. Measure (e)
        directly instead of guessing:
        `SELECT id, kind, handled_ms FROM events GROUP BY 1,2,3 HAVING COUNT(*)>1`
        (measured 2026-12-01 on this deployment: 1850 such groups, and exactly 1850 rows
        reported as `extra` on `handled` — duplicate rows inside the store, whose cause
        is a separate question this direction cannot answer).
      * **drifted** — the store has a row with this identity, but the *file's* body
        differs. Also not a lost *row*, but not silence either: something wrote the
        file without writing the store, so the store holds an older text. Reported by
        name and by differing field, and a failure unless `--no-lost`.

    The earlier docstring claimed "the store ahead of the file only happens in the
    sub-millisecond window". That is wrong and was measured wrong on the live
    deployment: a dispatch tombstone edited in place in `state/dispatch.jsonl` leaves
    the store holding the pre-edit version *forever*, and a `prune`/`retain` pass
    leaves whole classes of rows in one place only. So the question this function asks
    is per-row: "is this file row accounted for by some store row with the same
    identity?" — not "are the two lists equal".

    Keeping the directions apart is what makes this checkable on a live deployment: an
    exact comparison would go red on a race nobody cares about, and then someone would
    weaken it until it caught nothing.
    """
    lp, rp = paths(file_root), paths(out_root)
    diff = {}

    def match(name, file_rows, db_rows, allow_slim):
        """Account for every file row against the store, one row at a time.

        A handled row may be present (a) as written, (b) in the retention shape the
        current policy produces, or (c) — when the policy's field list has changed
        since that row was slimmed — as *some* row with the same identity. (c) matters
        because otherwise widening `SLIM_FIELDS` turns every previously slimmed row
        into a false "lost write" for a day, and the first person to see that would
        weaken the check.
        """
        ident_of = IDENTITY.get(name, _ident_raw)
        core_of = CORE.get(name, ident_of)
        dumps = [_dumps(r) for r in db_rows]
        idents = [ident_of(r) for r in db_rows]
        cores = [core_of(r) for r in db_rows]
        used = [False] * len(db_rows)
        by_exact, by_ident, by_core = {}, {}, {}
        for i, d in enumerate(dumps):
            by_exact.setdefault(d, []).append(i)
            by_ident.setdefault(idents[i], []).append(i)
            by_core.setdefault(cores[i], []).append(i)

        def take(pool, key):
            """Claim one unused store row under `key`, so duplicates cannot mask."""
            for i in pool.get(key, ()):
                if not used[i]:
                    used[i] = True
                    return i
            return None

        lost, drifted = [], []
        slimmed = 0
        for row in file_rows:
            if take(by_exact, _dumps(row)) is not None:
                continue
            if allow_slim:
                if take(by_exact, _dumps(slim_event(row))) is not None:
                    slimmed += 1
                    continue
                if take(by_ident, ident_of(row)) is not None:
                    slimmed += 1
                    continue
            hit = take(by_ident, ident_of(row))
            if hit is not None:
                fields = _diff_fields(row, db_rows[hit])
                drifted.append({"row": _describe(name, row),
                                "in_store": _describe(name, db_rows[hit]),
                                "differs_in": fields,
                                "note": _drift_note(row, db_rows[hit], fields)})
                continue
            same_key = [db_rows[i] for i in by_core.get(core_of(row), ())]
            if not same_key:
                why = "no store row carries this identity"
            else:
                fields = _diff_fields(row, same_key[0])
                why = ("the store holds fewer copies of this identical row than the file"
                       if not fields else
                       "the store has this key but differs in: " + ", ".join(fields))
            lost.append({"row": _describe(name, row), "why": why})

        return {"missing": len(lost), "extra": sum(1 for u in used if not u),
                "slimmed": slimmed, "lost": lost, "drifted": drifted}

    for name in ("pending", "handled", "approval_ledger", "dispatch", "sent", "wakes"):
        # A handled event may legitimately be present in its retention shape: the
        # policy is allowed to drop the prose, and the check must not call that a
        # lost write. Everything else is compared as written.
        got = match(name, _read_jsonl(lp[name]), _read_jsonl(rp[name]),
                    allow_slim=(name == "handled"))
        entry = {"missing": got["missing"], "extra": got["extra"]}
        if got["slimmed"]:
            entry["slimmed"] = got["slimmed"]
        # Named rows are capped: a fresh database would otherwise put every file row
        # in the report, and the count is what says how bad it is.
        if got["lost"]:
            entry["lost"] = got["lost"][:50]
        if got["drifted"]:
            entry["drifted"] = got["drifted"][:50]
        diff[name] = entry

    for name in ("state", "health", "approval_cache", "taskruns"):
        fa, fb = _load_json(lp[name], None), _load_json(rp[name], None)
        if isinstance(fa, dict) and isinstance(fb, dict):
            changed = [k for k in fa if k in fb and fa[k] != fb[k]]
            diff[name] = {"missing": len([k for k in fa if k not in fb]) + len(changed),
                          "extra": len([k for k in fb if k not in fa]),
                          "changed": changed[:5]}
        else:
            diff[name] = {"missing": 0 if fa == fb else (0 if fa is None else 1),
                          "extra": 0 if fa == fb else (1 if fb is not None else 0)}
    return diff


# ------------------------------------------------------------- dedupe window


def event_key(kind, key_extra, stamp, stable=False):
    """The same identity `scan.event_key` builds, spelled once here for the store.

    Duplicated rather than imported because `scan.py` is a script whose import has
    side effects (it resolves paths and imports sibling modules); the shape is pinned
    by a selftest that compares the two implementations over generated inputs.
    """
    return f"{kind}|{'stable' if stable else stamp}|{key_extra}"


def dedupe_admit(conn, session_id, key, kind=None, window=EVENT_KEY_WINDOW):
    """True the first time this key is seen, within the per-session window.

    Returns False when the key is already remembered. The window is trimmed to
    `window` keys per session — the same `del seen[:-25]` the file-based `emitted`
    list does, which is why this can be compared for equality against it.
    """
    kind = kind or str(key).split("|", 1)[0]
    with tx(conn):
        if conn.execute("SELECT 1 FROM event_keys WHERE session_id=? AND key=?",
                        (session_id, key)).fetchone():
            return False
        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM event_keys "
                           "WHERE session_id=?", (session_id,)).fetchone()[0]
        conn.execute("INSERT INTO event_keys(key, session_id, kind, seq) VALUES(?,?,?,?)",
                     (key, session_id, kind, seq))
        stale = [r["key"] for r in conn.execute(
            "SELECT key FROM event_keys WHERE session_id=? ORDER BY seq", (session_id,))][:-window]
        for key_old in stale:
            conn.execute("DELETE FROM event_keys WHERE session_id=? AND key=?",
                         (session_id, key_old))
    return True


def sync_event_keys(conn, session_id, keys, window=EVENT_KEY_WINDOW):
    """Make the stored window for one session equal to `keys` (its `emitted` list)."""
    keep = [str(k) for k in list(keys)[-window:]]
    have = [r["key"] for r in conn.execute(
        "SELECT key FROM event_keys WHERE session_id=? ORDER BY seq", (session_id,))]
    if have == keep:
        return
    conn.execute("DELETE FROM event_keys WHERE session_id=?", (session_id,))
    for i, key in enumerate(keep):
        conn.execute("INSERT OR REPLACE INTO event_keys(key, session_id, kind, seq) "
                     "VALUES(?,?,?,?)", (key, session_id, str(key).split("|", 1)[0], i))


# ---------------------------------------------------------------- mirror API


_mode_cache = {"mtime": None, "value": None, "path": None}


def _mode(path=None):
    path = path or MODE_PATH
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        return {name: True for name in MODULES}
    cached = _mode_cache
    if cached["path"] == path and cached["mtime"] == mtime:
        return cached["value"]
    data = _load_json(path, {})
    value = {name: bool((data.get("dual_write") or {}).get(name, True)) for name in MODULES}
    _mode_cache.update({"path": path, "mtime": mtime, "value": value})
    return value


def enabled(module, mode_path=None):
    """Is this module mirroring into the store right now?"""
    return bool(_mode(mode_path).get(module, True))


def set_mode(module, on, mode_path=None):
    """Flip one module's switch. This is the per-module revert step."""
    path = mode_path or MODE_PATH
    data = _load_json(path, {})
    if not isinstance(data, dict):
        data = {}
    dual = dict(data.get("dual_write") or {})
    dual[module] = bool(on)
    data["dual_write"] = dual
    data["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _write_json(path, data)
    return dual


def log_failure(module, exc):
    """A mirror failure must never be silent, and must never reach the caller."""
    try:
        os.makedirs(os.path.dirname(FAIL_LOG), exist_ok=True)
        with open(FAIL_LOG, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{module}] mirror failed: "
                     f"{type(exc).__name__}: {exc}\n")
    except OSError:
        pass


_conn = None


def _atexit_flush():
    """`PRAGMA optimize` at exit: the documented place for it with short processes.

    Every module here is a short-lived process (a scan, an approval cycle, a wake
    turn), so there is no long-running connection to optimise on. Closing also runs
    the WAL checkpoint, which is why `-wal` is normally absent.
    """
    global _conn
    if _conn is None:
        return
    try:
        _conn.execute("PRAGMA optimize")
        _conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except sqlite3.Error:
        pass
    finally:
        try:
            _conn.close()
        except sqlite3.Error:
            pass
        _conn = None


atexit.register(_atexit_flush)


def live_conn(db_path=None):
    """The process-wide connection, seeded from the legacy files on first use.

    Seeding lazily is what makes step 2 deployable without a maintenance window: the
    first scan after the merge imports the files it is about to keep writing, inside
    one transaction guarded by the `seeded_at` marker, so a second process racing it
    imports nothing.
    """
    global _conn
    if _conn is not None:
        return _conn
    conn = connect(db_path or DB_PATH)
    with tx(conn):
        row = conn.execute("SELECT value FROM meta WHERE key='seeded_at'").fetchone()
        if row is None:
            # Import inside the same transaction that marks the store seeded, so two
            # processes racing on the first scan cannot both import the files.
            import_from_files(conn, in_tx=True)
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('seeded_at', ?)",
                         (str(int(time.time())),))
    _conn = conn
    return conn


def close():
    global _conn
    if _conn is not None:
        try:
            _conn.close()
        finally:
            _conn = None


def mirror_at(module, action, path, name, *args, **kwargs):
    """Mirror only when `path` is the live file for `name` (see `is_live`)."""
    if not is_live(path, name):
        return None
    return mirror(module, action, *args, **kwargs)


def mirror_inbox(action, rows, pending_path, handled_path, *args, **kwargs):
    """The inbox owns two files; mirror only when both are the live pair."""
    if not (is_live(pending_path, "pending") and is_live(handled_path, "handled")):
        return None
    return mirror("inbox", action, rows, *args, **kwargs)


def mirror(module, action, *args, **kwargs):
    """Run one store write for a module; never raise, never change its result."""
    try:
        if not enabled(module):
            return None
        return action(live_conn(), *args, **kwargs)
    except Exception as exc:  # noqa: BLE001 — the legacy write must still happen
        log_failure(module, exc)
        _close_quietly()
        return None


def _close_quietly():
    global _conn
    if _conn is not None:
        try:
            _conn.close()
        except Exception:  # noqa: BLE001
            pass
        _conn = None


# ------------------------------------------------------------ write actions


def write_state(conn, state, session_ids=None):
    """Mirror `state.json`: only the sessions whose record actually changed.

    `session_ids` lets a caller say "these are the ones I touched" (the scan knows);
    without it every session's JSON is compared against the stored row, which is a
    read of ~600 KB and no write at all. Either way the write is O(changes): the
    whole point of the exercise.
    """
    sessions = state.get("sessions") or {}
    before = {r["id"]: r["state_json"] for r in conn.execute("SELECT id, state_json FROM sessions")}
    changed, removed = [], [sid for sid in before if sid not in sessions]
    with tx(conn):
        for sid, rec in sessions.items():
            payload = _dumps(rec)
            if before.get(sid) == payload:
                continue
            changed.append(sid)
            conn.execute(
                "INSERT INTO sessions(id, last_upd_ms, state_json) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET last_upd_ms=excluded.last_upd_ms, "
                "state_json=excluded.state_json",
                (sid, int((rec or {}).get("lastUpdMs") or 0), payload))
            sync_event_keys(conn, sid, (rec or {}).get("emitted") or [])
        for sid in removed:
            conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
            conn.execute("DELETE FROM event_keys WHERE session_id=?", (sid,))
        for key, value in state.items():
            if key == "sessions":
                continue
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)",
                         ("state." + key, _dumps(value)))
        # A top-level key that disappeared from the document must disappear here too,
        # or `--export-json` would resurrect it and the file would gain a key the
        # running code never wrote.
        present = ["state." + k for k in state if k != "sessions"]
        stale = [r["key"] for r in conn.execute(
            "SELECT key FROM meta WHERE key LIKE 'state.%'")]
        for key in stale:
            if key not in present:
                conn.execute("DELETE FROM meta WHERE key=?", (key,))
    return {"changed": len(changed), "removed": len(removed), "unchanged": len(sessions) - len(changed)}


def write_health(conn, health):
    """Append one scan's health row and keep the last HEALTH_KEEP."""
    ts = float(health.get("ts") or time.time())
    with tx(conn):
        conn.execute("INSERT OR REPLACE INTO health(ts, ok, detail_json) VALUES(?,?,?)",
                     (ts, int(bool(health.get("ok"))), _dumps(health)))
        conn.execute("DELETE FROM health WHERE ts NOT IN "
                     "(SELECT ts FROM health ORDER BY ts DESC LIMIT ?)", (HEALTH_KEEP,))
    return 1


def write_events(conn, events):
    """Append new pending events. At most ONE pending row per id.

    Deduping on "does this id have a pending row" is not enough, because a
    `task_review` id is deterministic and **hour-granular**
    (`task_review_event_id(task_id, runs_since, now_ms // 3600_000)`): the same id
    legitimately comes back for a second review inside the same hour. Two things then
    went wrong, measured on the live inbox on 2026-12-09:

    * the second emission was inserted as a *second pending row* next to the first,
      so the table could hold one id twice while pending;
    * `mark_handled`'s `UPDATE … WHERE state='pending'` then retired whichever row it
      hit, and its `row_json` equality fallback never matched a *different* act, so
      the row left `pending.jsonl` while the database still called it pending — and
      `export_to_files` rebuilds `pending.jsonl` from those rows. The acked event came
      back onto the card an hour later (`每日日记摘要`, handled 01:42 / re-emitted
      01:43), which read as "the ack did not take".

    So the pending set is made unique by id: a newer emission **replaces** the older
    pending row (its `row_json` carries the newer `detectedAtMs`, and the digest path
    in the detail is regenerated per poll). Handled rows are history and stay — an id
    may have many of them, which is what makes the ledger a log.
    """
    added = 0
    with tx(conn):
        for ev in events or []:
            eid = str(ev.get("id") or "")
            old = conn.execute(
                "SELECT seq FROM events WHERE id=? AND state='pending' ORDER BY seq",
                (eid,)).fetchall()
            if old:
                # Replace the first pending row in place and drop any others: one id,
                # one pending row, and the newest payload wins.
                conn.execute("UPDATE events SET emitted_ms=?, detail_json=?, row_json=? "
                             "WHERE seq=?", (_int_or_none(ev.get("detectedAtMs")
                                                         or ev.get("emittedAtMs")) or 0,
                                             _dumps(event_summary(ev.get("detail"))),
                                             _dumps(ev), old[0]["seq"]))
                for row in old[1:]:
                    conn.execute("DELETE FROM events WHERE seq=?", (row["seq"],))
                continue
            _insert_event(conn, ev, state="pending")
            added += 1
    return added


def mark_handled(conn, rows):
    """Move events to handled (ack or fold), preserving handling order.

    A row the store has never seen is inserted as handled rather than dropped: the
    store must be able to answer "what happened to that event" for events that were
    pending before the database was seeded.
    """
    moved = 0
    with tx(conn):
        next_seq = (conn.execute("SELECT COALESCE(MAX(handled_seq), 0) FROM events")
                    .fetchone()[0]) + 1
        for rec in rows or []:
            payload = _dumps(rec)
            handled_at = _int_or_none(rec.get("handledAtMs")) or _now_ms()
            # EVERY pending row with this id, not just the first: the id can repeat
            # (see `write_events`), and leaving one behind is what resurrected an
            # acked event on the card. `cur.rowcount` counts them all.
            cur = conn.execute("UPDATE events SET state='handled', handled_ms=?, handled_seq=?, "
                               "row_json=? WHERE id=? AND state='pending'",
                               (handled_at, next_seq, payload, str(rec.get("id") or "")))
            if cur.rowcount:
                moved += cur.rowcount
                next_seq += cur.rowcount
                continue
            already = conn.execute(
                "SELECT 1 FROM events WHERE id=? AND state='handled' AND row_json=?",
                (str(rec.get("id") or ""), payload)).fetchone()
            if already:
                # The *same* handling act replayed (a crash between the database and
                # the file, then a retry) is a no-op. A different act that reuses an
                # id is a new row, because the file appends one too: `task_review`
                # genuinely produced the same id on three separate polls.
                continue
            _insert_event(conn, rec, state="handled", handled_seq=next_seq)
            moved += 1
            next_seq += 1
    return moved


def write_approval_cache(conn, cache):
    """Sync the per-session approval cache: upsert what changed, drop what left."""
    changed = 0
    have = {r["key"]: r["payload_json"] for r in conn.execute(
        "SELECT key, payload_json FROM approvals")}
    with tx(conn):
        for key, value in (cache or {}).items():
            payload = _dumps(value)
            if have.get(key) == payload:
                continue
            changed += 1
            ts = float((value or {}).get("checkedAt") or 0) if isinstance(value, dict) else 0.0
            conn.execute("INSERT OR REPLACE INTO approvals(key, ts, payload_json) "
                         "VALUES(?,?,?)", (key, ts, payload))
        for key in have:
            if key not in (cache or {}):
                conn.execute("DELETE FROM approvals WHERE key=?", (key,))
    return {"changed": changed, "removed": len([k for k in have if k not in (cache or {})])}


def append_approval_ledger(conn, row):
    with tx(conn):
        conn.execute(
            "INSERT INTO approval_ledger(ts, session_id, request_id, action, row_json) "
            "VALUES(?,?,?,?,?)",
            (float(row.get("ts") or 0), row.get("sessionId"), row.get("requestId"),
             row.get("action"), _dumps(row)))
    return 1


def append_dispatch(conn, row):
    with tx(conn):
        conn.execute("INSERT INTO dispatch(session, ts, closed, row_json) VALUES(?,?,?,?)",
                     (row.get("session"), row.get("ts"), int(bool(row.get("closed"))),
                      _dumps(row)))
    return 1


def prune_dispatch(conn, sessions):
    """`dispatch.prune` drops a finished session whole; mirror exactly that."""
    sessions = list(sessions or ())
    if not sessions:
        return 0
    dropped = 0
    with tx(conn):
        for sid in sessions:
            dropped += conn.execute("DELETE FROM dispatch WHERE session=?", (sid,)).rowcount
    return dropped


def append_sent(conn, row):
    with tx(conn):
        conn.execute("INSERT INTO sent(ts, session_id, row_json) VALUES(?,?,?)",
                     (float(row.get("ts") or 0), row.get("sessionId"), _dumps(row)))
    return 1


def append_wake(conn, row):
    with tx(conn):
        conn.execute(
            "INSERT INTO wakes(ts, reason, pending, high_medium, row_json) VALUES(?,?,?,?,?)",
            (float(row.get("ts") or 0), row.get("reason"),
             _int_or_none(row.get("pending")), _int_or_none(row.get("highMedium")),
             _dumps(row)))
    return 1


def write_taskruns(conn, st):
    """Sync `taskruns.json`: one row per task, plus the two top-level keys."""
    st = st or {}
    tasks = st.get("tasks") or {}
    have = {r["task_id"]: r["state_json"] for r in conn.execute(
        "SELECT task_id, state_json FROM task_review")}
    changed = 0
    with tx(conn):
        for tid, rec in tasks.items():
            payload = _dumps(rec)
            if have.get(tid) == payload:
                continue
            changed += 1
            rec = rec or {}
            conn.execute(
                "INSERT INTO task_review(task_id, last_reviewed_ms, seen_runs, state_json) "
                "VALUES(?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
                "last_reviewed_ms=excluded.last_reviewed_ms, seen_runs=excluded.seen_runs, "
                "state_json=excluded.state_json",
                (tid, int(rec.get("lastReviewMs") or 0),
                 int(rec.get("runsSinceReview") or 0), payload))
        for tid in have:
            if tid not in tasks:
                conn.execute("DELETE FROM task_review WHERE task_id=?", (tid,))
        for key in ("lastPollMs", "lastError"):
            if key in st:
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)",
                             ("taskruns." + key, _dumps(st[key])))
            else:
                conn.execute("DELETE FROM meta WHERE key=?", ("taskruns." + key,))
    return {"changed": changed, "tasks": len(tasks)}


# ---------------------------------------------------------------- retention


#: How many bytes of full event prose to keep in `events`. Age alone does not bound
#: the table — a flood day (25 events per scan) inflates it — so retention is driven by
#: both: everything older than `days` loses its prose, and if the survivors still add
#: up to more than this, the oldest of them go too. Measured on the live database,
#: 3393 handled rows carried 5.0 MB of `row_json` and 3.6 MB of duplicated
#: `detail_json`; the file keeps the text forever, so this only bounds the store.
EVENT_PAYLOAD_BUDGET = 2 * 1024 * 1024


def retain(conn, days=30, max_payload_bytes=EVENT_PAYLOAD_BUDGET, now_ms=None, dry=False):
    """Trim old event payloads: identity and timestamps stay, prose does not.

    Three operations, all idempotent, none of them deletes a row:

      1. **normalise** `detail_json` to the summary everywhere. It used to hold the
         full `detail`, i.e. the same text as `row_json` — measured on the live
         database, `detail_json` was 3.6 MB against 5.0 MB of `row_json`.
      2. **slim by age**: every handled event whose `handled_ms` is older than `days`
         keeps id/kind/priority/session/timestamps/fold link and a `detail` summary.
      3. **slim by budget**: if the full-detail survivors still exceed
         `max_payload_bytes`, the oldest of them are slimmed until they fit. Age alone
         cannot bound this table (a flood day adds 25 events per scan); a byte budget
         can, and it degrades gracefully — the newest events are the ones kept whole.

    `inbox/handled.jsonl` is *not* touched: it keeps the full text, and
    `--export-json` reproduces exactly what the store holds.
    """
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    cutoff = now_ms - int(days * 86400 * 1000)
    report = {"days": days, "budget_bytes": max_payload_bytes,
              "normalised": 0, "slimmed_by_age": 0, "slimmed_by_budget": 0,
              "skipped": 0, "bytes_before": 0, "bytes_after": 0}
    rows = conn.execute(
        "SELECT seq, row_json, detail_json, handled_ms, state FROM events").fetchall()
    report["bytes_before"] = sum(len(r["row_json"]) + len(r["detail_json"]) for r in rows)

    parsed = {}
    for r in rows:
        try:
            parsed[r["seq"]] = json.loads(r["row_json"])
        except (TypeError, ValueError):
            report["skipped"] += 1

    def is_old(r):
        try:
            handled = int(r["handled_ms"] or 0)
        except (TypeError, ValueError):
            return False
        return handled > 0 and handled < cutoff

    def is_slim(r):
        return parsed.get(r["seq"], {}).get("_slim") is True

    chosen = {r["seq"] for r in rows
              if r["state"] == "handled" and r["seq"] in parsed
              and not is_slim(r) and is_old(r)}
    report["slimmed_by_age"] = len(chosen)
    if max_payload_bytes is not None:
        # Oldest first: what survives the budget is the newest detail.
        rest = sorted((r for r in rows
                       if r["state"] == "handled" and r["seq"] in parsed
                       and not is_slim(r) and r["seq"] not in chosen),
                      key=lambda r: int(r["handled_ms"] or 0))
        # `_dumps`, not `len(dict)`: the budget is bytes, and len() on a dict is the
        # number of keys — which silently made the budget a no-op the first time.
        used = sum(len(_dumps(parsed[r["seq"]])) for r in rest)
        for r in rest:
            if used <= max_payload_bytes:
                break
            chosen.add(r["seq"])
            used -= len(_dumps(parsed[r["seq"]]))
            report["slimmed_by_budget"] += 1

    plan = []
    for r in rows:
        summary = _dumps(event_summary(parsed.get(r["seq"], {}).get("detail")))
        slim = r["seq"] in chosen
        row_json = _dumps(slim_event(parsed[r["seq"]])) if slim else r["row_json"]
        if r["detail_json"] != summary:
            report["normalised"] += 1
        elif not slim:
            report["bytes_after"] += len(r["row_json"]) + len(r["detail_json"])
            continue
        report["bytes_after"] += len(row_json) + len(summary)
        plan.append((row_json, summary, r["seq"]))

    if not dry and plan:
        with tx(conn):
            for row_json, summary, seq in plan:
                conn.execute("UPDATE events SET row_json=?, detail_json=? WHERE seq=?",
                             (row_json, summary, seq))
    report["rows_touched"] = len(plan)
    report["reclaimable_bytes"] = max(0, report["bytes_before"] - report["bytes_after"])
    report["next"] = "store.py --compact" if plan and not dry else None
    return report


def compact(conn):
    """Reclaim what retention freed. A one-off maintenance command, not per scan.

    `VACUUM` rewrites the file, so it needs a moment where nothing else is writing;
    it is also what converts an existing database to `auto_vacuum=INCREMENTAL`
    (the pragma only takes effect on the next `VACUUM`). Afterwards, later retention
    runs can be reclaimed incrementally without a rewrite.
    """
    before = conn.execute("PRAGMA page_count").fetchone()[0]
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute("VACUUM")
    conn.execute("PRAGMA incremental_vacuum")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    after = conn.execute("PRAGMA page_count").fetchone()[0]
    return {"pages_before": before, "pages_after": after,
            "auto_vacuum": conn.execute("PRAGMA auto_vacuum").fetchone()[0]}


def probe_ledger(conn, ledger_path, request_id=None):
    """Exercise the approval ledger's *live* wiring and leave nothing behind.

    The table is empty on this deployment because no approval decision has ever been
    recorded (neither `state/approvals.jsonl` nor `reports/approvals.md` exists) —
    which is indistinguishable from "the mirror was never wired". So this writes one
    probe row through exactly the call `bin/approvals.py` makes, reads it back, and
    deletes it. A stubbed-out mirror or a wrong live path shows up as `rows_seen: 0`.
    """
    rid = request_id or "probe-" + str(int(time.time() * 1000))
    row = {"ts": time.time(), "at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "sessionId": "probe", "requestId": rid, "tool": "probe",
           "action": "probe", "detail": "store.py --probe approval_ledger"}
    before = conn.execute("SELECT COUNT(*) FROM approval_ledger").fetchone()[0]
    mirror_at("approvals", append_approval_ledger, ledger_path, "approval_ledger", row)
    conn2 = connect(conn.execute("PRAGMA database_list").fetchone()[2])
    try:
        seen = conn2.execute("SELECT COUNT(*) FROM approval_ledger WHERE request_id=?",
                             (rid,)).fetchone()[0]
    finally:
        conn2.close()
    if seen:
        with tx(conn):
            conn.execute("DELETE FROM approval_ledger WHERE request_id=?", (rid,))
    after = conn.execute("SELECT COUNT(*) FROM approval_ledger").fetchone()[0]
    return {"mirror_enabled": enabled("approvals"),
            "live_path": is_live(ledger_path, "approval_ledger"),
            "rows_before": before, "rows_seen": seen, "rows_after": after,
            "cleaned": seen > 0 and after == before}


# --------------------------------------------------------------------- stats


def store_stat(conn=None, root=None):
    own = conn is None
    conn = conn or connect()
    try:
        out = {
            "db": os.fspath(conn.execute("PRAGMA database_list").fetchone()[2]),
            "schema_version": (conn.execute("SELECT value FROM meta WHERE key='schema_version'")
                               .fetchone() or ["?"])[0],
            "tables": {},
            "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
            "sizes": {},
        }
        for name in ("sessions", "events", "event_keys", "approvals", "approval_ledger",
                     "dispatch", "sent", "wakes", "task_review", "health", "meta"):
            out["tables"][name] = conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        out["events_pending"] = conn.execute(
            "SELECT COUNT(*) FROM events WHERE state='pending'").fetchone()[0]
        out["bytes"] = {}
        for label, sql in (
                ("events.row_json", "SELECT SUM(LENGTH(row_json)) FROM events"),
                ("events.detail_json", "SELECT SUM(LENGTH(detail_json)) FROM events"),
                ("sessions.state_json", "SELECT SUM(LENGTH(state_json)) FROM sessions"),
                ("approvals.payload", "SELECT SUM(LENGTH(payload_json)) FROM approvals"),
                ("wakes.row_json", "SELECT SUM(LENGTH(row_json)) FROM wakes"),
                ("dispatch.row_json", "SELECT SUM(LENGTH(row_json)) FROM dispatch"),
                ("sent.row_json", "SELECT SUM(LENGTH(row_json)) FROM sent")):
            out["bytes"][label] = conn.execute(sql).fetchone()[0] or 0
        out["pages"] = {"count": conn.execute("PRAGMA page_count").fetchone()[0],
                        "size": conn.execute("PRAGMA page_size").fetchone()[0],
                        "freelist": conn.execute("PRAGMA freelist_count").fetchone()[0],
                        "auto_vacuum": conn.execute("PRAGMA auto_vacuum").fetchone()[0]}
        out["events_slim"] = conn.execute(
            "SELECT COUNT(*) FROM events WHERE row_json LIKE '%\"_slim\": true%'").fetchone()[0]
        for label, path in (("db", out["db"]), ("wal", out["db"] + "-wal"),
                            ("shm", out["db"] + "-shm")):
            out["sizes"][label] = os.path.getsize(path) if os.path.exists(path) else 0
        root = root or WATCH
        for name, path in paths(root).items():
            out["sizes"]["legacy_" + name] = os.path.getsize(path) if os.path.exists(path) else 0
        return out
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------- selftest


def _fixture(root):
    """A small legacy tree carrying every shape the live files have.

    Deliberately includes the awkward ones: 27 dedupe keys (so the 25-key window has
    to trim), 3 handled rows sharing an id (the real inbox has that), a folded row, an
    external event with `thread_key`, an unknown top-level state key (forward
    compatibility), a closed dispatch plus its tombstone, a task with no
    `lastReviewMs`, and non-ASCII text in every file.
    """
    p = paths(root)
    emitted = [f"awaiting_user|{1792000000000 + i}|{i}" for i in range(27)]
    state = {
        "sessions": {
            "s1": {"lastUpdMs": 1792111449609, "emitted": emitted, "failedRuns": 0,
                   "sig": "1792111449609|0", "lastOrdinal": 657, "lastKind": "assistant"},
            "s2": {"sig": "1|1", "streamingSinceMs": 1792111000000, "pendingNew": True,
                   "rewound": ["stalled"]},
            "s3": {},
        },
        "deferred": ["s2", "s3"],
        "lastScanTs": 1792111449.5,
        "peakSessions": 1702,
        "peakSessionsTs": 1792100000.25,
        "somethingNew": {"nested": [1, 2, {"中文": "值"}]},
    }
    _write_json(p["state"], state)
    _write_json(p["health"], {"ts": 1792111449.5, "ok": True, "baseline": False,
                              "sessionsTotal": 1702, "active": 83, "events": 0,
                              "degraded": "会话列表收缩 1900 -> 1702"})
    pending = [
        {"id": "ev_1", "kind": "awaiting_user", "priority": "medium", "sessionId": "s1",
         "sessionName": "甲会话", "detectedAtMs": 1792111000000,
         "detail": {"questionLike": True, "lastAssistantText": "要我做吗？"}},
        {"id": "ev_2", "kind": "external", "priority": "high", "sessionId": "",
         "detectedAtMs": 1792111100000,
         "detail": {"action_class": "observe", "thread_key": "owner/repo#12",
                    "payload_ref": "state/x.md"}},
        {"id": "ev_3", "kind": "task_review", "priority": "medium", "sessionId": "",
         "detectedAtMs": 1792111200000,
         "detail": {"task_id": "tsk_1", "runsSinceReview": 6}},
    ]
    _write_jsonl(p["pending"], pending)
    handled = []
    for i in range(5):
        handled.append({"id": f"ev_h{i}", "kind": "new_session", "priority": "low",
                        "sessionId": f"s{i}", "detectedAtMs": 1792100000000 + i,
                        "handledAtMs": 1792101000000 + i, "detail": {}})
    for i in range(3):
        handled.append({"id": "evt_task_review_dup", "kind": "task_review",
                        "priority": "medium", "sessionId": "",
                        "detectedAtMs": 1792102000000 + i,
                        "handledAtMs": 1792103000000 + i, "detail": {"task_id": "tsk_1"}})
    handled.append({"id": "ev_folded", "kind": "awaiting_user", "priority": "low",
                    "sessionId": "s1", "detectedAtMs": 1792104000000,
                    "handledAtMs": 1792105000000, "foldedInto": "ev_1",
                    "foldedReason": "superseded by a later event of the same kind "
                                    "for the same session", "detail": {}})
    _write_jsonl(p["handled"], handled)
    _write_json(p["approval_cache"],
                {"s1": {"checkedAt": 1792111449.1, "updatedAtMs": 1792111449609},
                 "s2": {"checkedAt": 1792111449.2, "updatedAtMs": 1792111000000}},
                indent=None, sort_keys=True)
    _write_jsonl(p["approval_ledger"], [
        {"ts": 1792110000.5, "at": "2026-10-15 21:40:00", "sessionId": "s1",
         "sessionName": "甲", "requestId": "req_1", "tool": "bash",
         "detail": "{\"cmd\": \"ls\"}", "action": "approve", "rc": 0,
         "result": "ok"},
        {"ts": 1792110100.5, "at": "2026-10-15 21:41:40", "sessionId": "s2",
         "requestId": "req_2", "tool": "write", "action": "escalated",
         "reason": "deny-pattern: --force"},
    ])
    _write_jsonl(p["dispatch"], [
        {"ts": "2026-10-25T20:43:35+08:00", "session": "ss1", "title": "验证",
         "accept": "贴出复现原文", "repo": "/tmp/repo", "note": "备注", "closed": False},
        {"ts": "2026-10-25T21:42:46+08:00", "session": "ss2", "title": "落地",
         "accept": "提交号", "repo": "", "note": "", "closed": False,
         "close_when": "pr-merged:o/r#7"},
        {"ts": "2026-10-25T22:00:00+08:00", "session": "ss1", "title": "验证",
         "accept": "贴出复现原文", "repo": "/tmp/repo", "note": "备注", "closed": True,
         "closed_why": "done", "closed_at": "2026-10-26T09:00:00+08:00"},
    ])
    _write_jsonl(p["sent"], [
        {"ts": 1792087489.719229, "sessionId": "s1", "note": "授权查外键错误"},
        {"ts": 1792087668.984959, "sessionId": "s2", "note": "不要自己删 APK"},
    ])
    _write_jsonl(p["wakes"], [
        {"ts": 1792038059.5198138, "reason": "events", "pending": 1, "highMedium": 1},
        {"ts": 1792039215.279207, "reason": "heartbeat", "pending": 0, "highMedium": 0},
    ])
    _write_json(p["taskruns"], {
        "tasks": {
            "tsk_1": {"name": "AI 日报简报", "seenRunIds": ["trn_a", "trn_b"],
                      "runsSinceReview": 3, "lastReviewMs": 1792100000000,
                      "firstSeenMs": 1792000000000, "failureStreak": 1,
                      "reviewPending": False, "reviewEmittedRuns": 0},
            "tsk_2": {"name": "PR sweep", "seenRunIds": [], "runsSinceReview": 0},
        },
        "lastPollMs": 1792111449000,
    })
    return root


def selftest():
    """Fixture round-trip: import → export → every file semantically unchanged."""
    checks = []

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))
        print(f"{'ok  ' if ok else 'FAIL'}  {name}" + (f"  :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src")
        out = os.path.join(tmp, "out")
        db = os.path.join(tmp, "fixture.db")
        _fixture(src)
        conn = connect(db)
        counts = import_from_files(conn, src)
        check("import covers every file", all(counts.get(k) for k in (
            "sessions", "pending", "handled", "approvals", "dispatch", "sent", "wakes",
            "tasks")), str(counts))
        check("duplicate handled ids survive the import", counts["handled"] == 9,
              f"handled={counts['handled']}")
        export_to_files(conn, out)
        problems = compare_trees(src, out)
        check("import → export is semantically identical", not problems, ", ".join(problems))

        # Round-trip twice: a second export must equal the first (no drift).
        out2 = os.path.join(tmp, "out2")
        conn2 = connect(os.path.join(tmp, "fixture2.db"))
        import_from_files(conn2, out)
        export_to_files(conn2, out2)
        check("a second import→export does not drift", not compare_trees(src, out2),
              ", ".join(compare_trees(src, out2)))

        # The 25-key window is applied on import, and the export still reproduces the
        # stored `emitted` list (which the file logic trims to 25 itself).
        kept = conn.execute("SELECT COUNT(*) FROM event_keys WHERE session_id='s1'").fetchone()[0]
        check("dedupe window trimmed to 25", kept == 25, f"keys={kept}")
        check("a record keeps keys the store does not interpret",
              len(json.loads(conn.execute(
                  "SELECT state_json FROM sessions WHERE id='s1'").fetchone()[0])["emitted"]) == 27)

        # Every write is a mirror: a failure must never raise into the caller.
        class Boom:
            def execute(self, *a):
                raise RuntimeError("no such table")

        try:
            write_state(Boom(), {"sessions": {}})
        except RuntimeError:
            check("write_state still raises on a broken connection (caller decides)", True)
        else:
            check("write_state still raises on a broken connection (caller decides)", False)
        global DB_PATH, MODE_PATH, FAIL_LOG
        saved_paths = (DB_PATH, MODE_PATH, FAIL_LOG)
        DB_PATH = os.path.join(tmp, "live.db")
        MODE_PATH = os.path.join(tmp, "store-mode.json")
        FAIL_LOG = os.path.join(tmp, "logs", "store.log")
        _mode_cache.update({"path": None, "mtime": None, "value": None})
        close()
        try:
            check("mirror() swallows a failure and reports it",
                  mirror("scan", lambda _c: 1 / 0) is None)
            logged = (open(FAIL_LOG, encoding="utf-8").read()
                      if os.path.exists(FAIL_LOG) else "")
            check("the mirror failure was logged, not swallowed silently",
                  "[scan] mirror failed" in logged, logged.strip()[:80])
            set_mode("inbox", False)
            check("one module can be switched off", not enabled("inbox") and enabled("scan"))
            set_mode("inbox", True)
            check("and switched back on", enabled("inbox"))
            check("a temp path is not mistaken for the live one",
                  is_live(os.path.join(tmp, "pending.jsonl"), "pending") is False
                  and is_live(paths()["pending"], "pending") is True)
        finally:
            close()
            DB_PATH, MODE_PATH, FAIL_LOG = saved_paths
            _mode_cache.update({"path": None, "mtime": None, "value": None})

        # A second, independent writer must not see "database is locked".
        conn3 = connect(db)
        with tx(conn3):
            conn3.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('probe','1')")
        check("a second connection can write the same database", True)
        conn.close()
        conn2.close()
        conn3.close()

    failed = [c for c in checks if not c[1]]
    print(f"-- store selftest: {len(checks) - len(failed)}/{len(checks)} ok")
    return 0 if not failed else 1


# ---------------------------------------------------------------------- CLI


def main(argv):
    global DB_PATH
    ap = argparse.ArgumentParser(description="SQLite store for the supervisor's state")
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--root", default=None, help="legacy tree (default: this checkout)")
    ap.add_argument("--from-json", action="store_true", help="import today's files")
    ap.add_argument("--export-json", metavar="DIR", default=None,
                    help="write the store back out in today's file formats")
    ap.add_argument("--check-consistency", action="store_true",
                    help="compare the live database against the live files")
    ap.add_argument("--no-lost", action="store_true",
                    help="with --check-consistency: fail only on a row the files have "
                         "and the store does not. Both other directions (extra rows, and "
                         "a row whose body drifted) are reported by name but not failed")
    ap.add_argument("--disable", default=None, metavar="MODULES",
                    help="comma-separated module switch to turn off")
    ap.add_argument("--enable", default=None, metavar="MODULES")
    ap.add_argument("--retain", action="store_true",
                    help="trim event payloads older than --days (identity is kept)")
    ap.add_argument("--days", type=float, default=30.0,
                    help="how many days of full event detail to keep (default 30)")
    ap.add_argument("--dry-run", action="store_true",
                    help="with --retain/--compact: report, write nothing")
    ap.add_argument("--compact", action="store_true",
                    help="VACUUM: reclaim what --retain freed (one-off)")
    ap.add_argument("--probe", default=None, choices=[None, "approval_ledger"],
                    help="exercise one table's live wiring and clean up after itself")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("cmd", nargs="?", default=None, choices=[None, "stat", "modules"])
    args = ap.parse_args(argv)

    # Every CLI path must agree on which database it is talking about, including the
    # ones that go through `live_conn()` (the probe). Without this the probe wrote to
    # the checkout's own store and then reported `rows_seen: 0` for the `--db` one —
    # a probe that silently tests the wrong file is worse than no probe.
    DB_PATH = args.db

    if args.selftest:
        return selftest()

    if args.disable or args.enable:
        names = (args.disable or args.enable or "").split(",")
        for name in [n.strip() for n in names if n.strip()]:
            if name not in MODULES:
                print(f"unknown module {name!r}; known: {', '.join(MODULES)}", file=sys.stderr)
                return 2
        for name in [n.strip() for n in (args.disable or "").split(",") if n.strip()]:
            set_mode(name, False)
        for name in [n.strip() for n in (args.enable or "").split(",") if n.strip()]:
            set_mode(name, True)
        print(json.dumps(_mode(), ensure_ascii=False))
        return 0

    if args.cmd == "modules":
        print(json.dumps(_mode(), ensure_ascii=False, indent=1))
        return 0

    if args.from_json:
        root = args.root or WATCH
        existed = os.path.exists(args.db)
        conn = connect(args.db)
        try:
            counts = import_from_files(conn, root, log=lambda m: print(m))
        finally:
            conn.close()
        print(f"imported {json.dumps(counts, ensure_ascii=False)} "
              f"from {root} into {args.db}"
              + ("" if existed else " (new database)"))
        return 0

    if args.export_json:
        conn = connect(args.db)
        try:
            counts = export_to_files(conn, args.export_json)
        finally:
            conn.close()
        print(f"exported {json.dumps(counts, ensure_ascii=False)} to {args.export_json}")
        return 0

    if args.check_consistency:
        root = args.root or WATCH
        db = args.db
        if not os.path.exists(db):
            print(f"no database at {db}: nothing to compare (this is not the deployment "
                  f"checkout, or step 1 has not run yet)")
            return 0
        diff = consistency_diff(root, db)
        lost = {k: v for k, v in diff.items() if v.get("missing")}
        ahead = {k: v for k, v in diff.items() if v.get("extra")}
        drift = {k: v for k, v in diff.items() if v.get("drifted")}

        def named_missing(entries):
            """One line per row the report can point at (see diff_trees)."""
            for k, entry in entries.items():
                for row in entry.get("lost", []):
                    print(f"  missing  {k:<16} {row['row']} :: {row['why']}")

        def named_drift(entries, suffix=""):
            for k, entry in entries.items():
                for row in entry.get("drifted", []):
                    print(f"  drifted  {k:<16} {row['row']} :: edited in one place only: "
                          f"{row.get('note') or ', '.join(row['differs_in'])}{suffix}")

        if lost or (ahead and not args.no_lost) or (drift and not args.no_lost):
            bits = []
            if lost:
                bits.append("missing from db: " + ", ".join(
                    f"{k}={v['missing']}" + (f" {v['changed']}" if v.get('changed') else "")
                    for k, v in lost.items()))
            if ahead:
                bits.append("only in db: " + ", ".join(
                    f"{k}={v['extra']}" for k, v in ahead.items()))
            if drift and not args.no_lost:
                bits.append("drifted: " + ", ".join(
                    f"{k}={len(v['drifted'])}" for k, v in drift.items()))
            print("INCONSISTENT: " + "; ".join(bits))
            named_missing(lost)
            named_drift(drift)
            if ahead:
                print("  (the `only in db` rows are the store's history — the retention "
                      "shape, superseded versions, or rows `prune` dropped from the file)")
            return 1
        if ahead or drift:
            bits = []
            if ahead:
                bits.append("store ahead of the files in "
                            + ", ".join(f"{k}={v['extra']}" for k, v in ahead.items())
                            + " (history: the store-first window, retention, or pruned rows)")
            if drift:
                bits.append(f"{sum(len(v['drifted']) for v in drift.values())} rows "
                            "differ in content (drifted, not a lost row)")
            # Rows the store accounts for only by identity (the retention shape). They
            # are not lost, but a check that kept them quiet would be hiding the one
            # path where "matched" does not mean "the same bytes are here".
            only_ident = {k: v["slimmed"] for k, v in diff.items() if v.get("slimmed")}
            if only_ident:
                bits.append("matched by identity only (retention shape): "
                            + ", ".join(f"{k}={n}" for k, n in only_ident.items()))
            print("consistent for lost writes; " + "; ".join(bits))
            named_drift(drift, " (not a lost row)")
            return 0
        print(f"consistent: {db} agrees with {root} on all {len(LEGACY)} legacy files")
        return 0

    if args.retain:
        conn = connect(args.db)
        try:
            before = store_stat(conn=conn)
            report = retain(conn, days=args.days, dry=args.dry_run)
            after = store_stat(conn=conn) if not args.dry_run else before
        finally:
            conn.close()
        report["db_bytes_before"] = before["pages"]["count"] * before["pages"]["size"]
        report["db_bytes_after"] = after["pages"]["count"] * after["pages"]["size"]
        report["dry_run"] = bool(args.dry_run)
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0

    if args.compact:
        if args.dry_run:
            print(json.dumps(store_stat(root=args.root)["pages"], ensure_ascii=False))
            return 0
        conn = connect(args.db)
        try:
            print(json.dumps(compact(conn), ensure_ascii=False))
        finally:
            conn.close()
        return 0

    if args.probe:
        if args.probe != "approval_ledger":
            print(f"no probe for {args.probe!r}", file=sys.stderr)
            return 2
        conn = connect(args.db)
        try:
            report = probe_ledger(conn, paths(args.root or WATCH)["approval_ledger"])
        finally:
            conn.close()
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0 if report["rows_seen"] == 1 and report["cleaned"] else 1

    if args.cmd == "stat":
        print(json.dumps(store_stat(root=args.root), ensure_ascii=False, indent=1))
        return 0

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
