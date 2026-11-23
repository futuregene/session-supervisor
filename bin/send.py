#!/usr/bin/env python3
"""Send a message into another session without ever touching its cwd.

Wraps `future run --session <id> --cwd <the target's own cwd> "<text>"` in the
background with a timeout, records it in the anti-loop guard, and logs the result.

Two sessions are never relayed into:

- one that is still mid-run (see `busy()`): the relay would be based on a snapshot
  that is already stale, and it would only be read after the run in flight
  finishes. Wait for the next wake and send then, with the new progress actually
  in hand (user, 2026-10-16);
- one started by the goal control plane (`future goal`) — see `goal_owned()`. It is
  driven by its own loop and the user does not want relay traffic reaching it
  (2026-10-16). The supervisor session itself is carved out.

And no message is sent whose whole content is "take note": if the target has
nothing to change or execute, the record belongs in journal/reports, not in the
target's context — a send there starts a run and spends the user's credits to tell
an agent to do nothing (see `quiet_intent()`; user, 2026-10-16).

A session whose last turn ended on a choice card **is relayable** (user, 2026-11-17,
revoking the 2026-11-16 rule). That gate refused every card on the grounds that the
choice was the user's; it is now one judgement instead of one prohibition: a product
or direction decision still belongs to the user (`reports/needs-you.md`), while an
implementation choice — which of two fixes, which order, whether to also do the small
thing — may be answered here like any other question. `has_choice_card()` stays, as
the signal that tells an operator the target is parked on a question, not as a block.

`--force` overrides all of these, for a genuine stop order/correction.

A **new feature** gets a **new session**, not a reused one (user, 2026-10-16:
「如果是某一个仓库的新功能，不要沿用这个仓库下面已有的会话，而是要新开一个会话来实现，
这样就没有上下文的历史包袱」). Reusing a session carries its whole history into the new work —
the agent pays for it on every request and misreads it as context. So:

  send.py --new --cwd <repo> --name "<the feature>" <text-file>

creating the session is this script's job precisely because a brand-new session is not
in the session list yet, and resolving its cwd is the one step that needs the agent.

  send.py <session-id> <text-file> [--timeout 1800] [--note "..."] [--wait] [--force]

The one gate that comes from outside: an event from `bin/trigger.py` carries an
`action_class`, and only `act` may write. Pass `--action-class act` (or `--event <id>`,
which reads the class from the inbox record and cannot be talked around) for a send that
belongs to such an event; `observe`, `triage`, an empty or an unknown value is refused
with exit 6 and no side effect at all — no session, no deferred row, no guard record.
A send with neither flag is the manual path and behaves exactly as it always did.
"""
import argparse
import contextlib
import datetime
import io
import json
import os
import re
import subprocess
import sys
import time

WATCH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# One definition of "a goal session" for both gates (this relay and `bin/scan.py`).
import goal_sessions  # noqa: E402

# Locating `future`/`python3`: discovery, not a hardcoded Homebrew path (see toolpath.py).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from toolpath import future_exe, tool_path, config_path  # noqa: E402
FUTURE = future_exe()
# No bash in this file any more: the relay used to be a bash one-liner and that is
# exactly what broke it (see `deliver()`). `future run` takes an argument list now.
LOGDIR = os.path.join(WATCH, "logs")
# How long `spawn_delivery` watches a freshly started relay before calling it in flight.
# Long enough for an immediate failure (`command not found`, permission denied), short
# enough not to hold the turn. A module constant so the selftest need not sleep.
SPAWN_CHECK_SECONDS = 8.0
# A relayed message starts with this heading (see `frame()`); the legacy form
# `[会话总管 <id> 转达] …` is still recognised so old sends keep being counted.
RELAY_HEADING = "### 会话总管转达"
# The one boundary a target cannot infer from the task text, so it rides in every
# relay: acting on the *user's* public identity (closing an issue, commenting on a
# remote, mailing anyone) is a whitelist item even when the finding is sound. On
# 2026-11-05 session 0f0b18f5 diagnosed issue #1523 correctly and then closed it as
# NOT_PLANNED on its own — a public action under the user's account that only he
# can authorise. It is stated as a hand-back, not a prohibition, so a target with a
# genuinely public step still gets there through this facility instead of silently.
BOUNDARY_LINE = ("**边界** 只做正文要求的事；改远端公开状态（关/开 issue、发评论、"
                 "对外发送）、发版、部署、删数据，或**读凭据文件**（token / AK / SK / "
                 "`frpc.toml` 之类），先回一句，由会话总管去问用户。")
LEGACY_PREFIX = re.compile(r"^\[会话总管[^\]]*\]\s*")
# A topic line written *into the body* by mistake. The header already carries one
# (`**主题** <note>`), so a body-level line produced two of them in the delivered
# message (user, 2026-10-16: 「怎么有两行主题，一行就行了」). Accept both the
# `**主题** x` and plain `主题：x` spellings, with or without a colon.
BODY_TOPIC = re.compile(r"^\s*(?:\*\*)?主题(?:\*\*)?\s*[：:]?\s*(?P<text>\S.*?)\s*$")
# Phrases that *contain* a quiet marker but mean the opposite: they tell the target
# to stop asking and get on with it. Without this list, a directive opening with
# 「不用再问了，直接派 X」 is read as "nothing to do" and refused (measured
# 2026-10-19: a real go-ahead was refused once before the wording was changed).
ANTI_QUIET = ("不用再问", "不要再问", "不必再问", "别问我", "不用等我", "不必等我",
              "别等我", "不需要你回答", "不用回复我")
QUIET = ("只知悉", "不需要你执行", "不必执行", "不必回复", "无需回复", "不用回复",
         "不需要你", "不需要做", "不需要再", "不用做", "不用再", "不必做", "不必再",
         "不必重开", "不用重开", "不要重开", "不用管", "已过期",
         "保持现状", "保持可见", "不要动", "不用动", "到此收尾",
         "无需动作", "无待办", "不需要任何动作")
# The intent label `frame()` derives from those phrases. `quiet_intent()` reads the
# framed first line, so the gate and the header a target sees cannot disagree.
QUIET_LABEL = "只知悉 · 不必回复"
# The goal plane appends this boundary to a worker session's system prompt
# (`orchestration/goal/src/decision/goal_boundary.rs`). Since append settings are
# recorded with the session and readable (`future session status <id> --json`), it
# is the one in-band marker that identifies a goal-launched session no matter
# where the goal lives.
#
# Since 2026-10-16 the detection itself lives in `bin/goal_sessions.py`, because
# the scanner needs the same answer (the user asked that goal sessions not wake
# the supervisor either). These names stay as aliases so the documented API of
# this module — and the pins in `bin/selfcheck.py` — keep meaning what they say.
GOAL_BOUNDARY_MARKER = goal_sessions.BOUNDARY_MARKER
# Where a goal's state may live, for the weaker name-based fallback: goals predate
# the recorded append, so their worker sessions carry no marker. Each root is
# checked for `.future/goal` and the legacy `.future/loop`.


def _cfg_bool(key, default):
    """`bin/config.json` value for `key`, or `default` when absent/unreadable.

    Read at import: a relay run is a short-lived process, and the switch only
    governs relaying — so it stays cheap to flip (no code change, no restart).
    """
    try:
        with open(config_path(), encoding="utf-8") as fh:
            value = json.load(fh).get(key, default)
    except (OSError, ValueError):
        return default
    return value if isinstance(value, bool) else default


# `relay_skip_goal_sessions: true` (the default) means "do not relay into a goal
# worker". Named for what it *does*: the earlier `GOAL_TARGET_ALLOWED = not …`
# read as its own opposite and shipped inverted once.
SKIP_GOAL_SESSIONS = _cfg_bool("relay_skip_goal_sessions", True)


def run(args, timeout=60):
    env = dict(os.environ)
    env["PATH"] = tool_path()
    p = subprocess.run([FUTURE] + args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env)
    return p.returncode, p.stdout, p.stderr


def read_state(sid):
    """One `session status` call, shared by both send guards: `(state, ok)`.

    `ok` is False when the state cannot be read — the callers warn and proceed
    rather than treating "unknown" as "idle" (silently sending) or as "blocked"
    (silencing the relay every time the agent restarts).
    """
    rc, out, err = run(["session", "status", sid, "--json"])
    if rc != 0:
        print(f"note: cannot read the run state of {sid} ({err.strip()[:120]}); "
              "sending anyway — check the target yourself")
        return None, False
    try:
        return json.loads(out), True
    except ValueError:
        print(f"note: unparseable run state for {sid}; sending anyway")
        return None, False


def busy(state):
    """`True` when the target is still mid-run, `None` when it cannot be told.

    Why refuse instead of enqueueing: the default `busy_policy` is
    `enqueue_if_busy`, so the text lands *after* the run in flight. The message was
    written from what the scanner had seen *before* that progress, so by the time
    it is read it is answering a superseded state — and the target acts on the
    older instruction (docs/gotcha-send.md A3 measured exactly this: a correction
    queued behind a 34-minute run landed 31 minutes after the merge it meant to
    stop). Waiting for the next wake costs one scan interval and produces a
    message written against the real latest progress.

    `None` is not `False`: an unreadable state must not silently pass for "idle".
    """
    return None if state is None else state.get("isStreaming") is True


def goal_objectives(roots=None):
    """Objectives of the goals whose state lives under the configured roots."""
    return goal_sessions.objectives(roots)


def goal_owned(sid, status=None, roots=None, extra_roots=(), workers=None):
    """`(True, why)` when the target was started by `future goal`.

    Why refuse: a goal worker is driven by its own control plane (one todo per
    turn, claims and leases). Relaying into it mixes a second driver into that
    loop, and the user asked for it to stop (2026-10-16). Nothing is lost by
    waiting: findings worth acting on belong in the goal's own ledger or with the
    user, not as a chat turn inside a worker.

    Detection lives in `bin/goal_sessions.py` (shared with `bin/scan.py`). Three
    signals, strongest first: the plane's own `worker_session_bound` record (exact;
    survives a rename), the goal boundary in the session's system prompt, and the
    session name being the objective. `extra_roots` carries the target's own cwd,
    because a goal's registry sits in the goal's state root — which is where its
    workers run, including a worktree the fixed roots do not cover.
    """
    if workers is None:
        workers = goal_sessions.worker_sessions(roots=roots, extra_roots=extra_roots)
    return goal_sessions.owned(status, roots=roots, extra_roots=extra_roots,
                               workers=workers, sid=sid)


def supervisor_session():
    """The id of the live supervisor conversation, or `""`.

    Carved out of the goal rule: the supervisor runs under a goal of its own
    (it runs under a goal of its own), so a mis-tagged session must never silence the relay
    that the whole facility depends on.
    """
    return goal_sessions.supervisor_session()


def run_py(args, timeout=120):
    """Run a local script with the same interpreter.

    `run()` prepends the `future` binary to every argument list, so using it for
    `bin/guard.py` actually executed `future python3 …/guard.py`. That used to be
    harmless only by accident: before PR #1107 an unknown group printed the help
    and exited 0, so the guard silently "passed" for every send (i.e. the
    anti-loop limit was not being enforced at all). Once #1107 made an unknown
    group an error, the same call returned 1 with an empty stdout, and every send
    was refused with `guard: ` (blank) — a misleading block.
    """
    env = dict(os.environ)
    env["PATH"] = tool_path()
    p = subprocess.run([sys.executable] + args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, env=env)
    return p.returncode, p.stdout, p.stderr


def take_body_topic(body):
    """Pop a leading `主题…` line out of the body; return `(topic, body)`.

    The relay header already states the topic (`**主题** <note>`), so a topic line
    left in the body is always a second one — the delivered message looked like
    an accident with two.

    When no `--note` was given the body's line is *promoted* to the topic instead
    of being deleted: the author meant it as the subject, and silently dropping it
    would lose the one line a reader scans first.
    """
    first, sep, rest = body.partition("\n")
    match = BODY_TOPIC.match(first)
    if not match:
        return "", body
    return match.group("text").rstrip("* "), (rest.lstrip() if sep else "")


def frame(text, sid, note="", intent=None):
    """Wrap the body in the standard relay header.

    The message lands in another agent session and is rendered as Markdown, so a
    `[会话总管 …]` square-bracket prefix reads as a stray link-ish token. A level-3
    heading carries everything the target actually has to act on and keeps the
    words `会话总管转达` in the first line, which is what `guard.py` counts.

    Two fields were dropped on the user's report (2026-10-16: 「在 markdown 下…
    多余的字段，能删则删」): the 56-character session id, which no target session
    does anything with, and the metadata blockquote that repeated `会话总管` a
    second time. Hiding `非用户本人` inside a quote also invited skimming past it,
    and it is the one fact a target must not misread — whether its authority is
    the *user* or this facility. It rides in the heading now.

    A topic line left in the *body* is folded into the header rather than shown
    twice (same report: 「怎么有两行主题，一行就行了」) — see `take_body_topic`.
    """
    body = text.lstrip()
    if body.startswith(RELAY_HEADING):
        return body  # already framed: never nest two headers
    rest = ""
    m = LEGACY_PREFIX.match(body)
    if m:
        first, _, tail = body[m.end():].partition("\n")
        rest, body = first.strip(), tail.lstrip()
    body_topic, body = take_body_topic(body)
    if not note:
        note = body_topic  # promote, don't discard
    if intent is None:
        # Probe the *opening line* only: a body that asks for work and mentions
        # "keep as is" three paragraphs later is still a message that asks for
        # work. Falls back to the head of the body when there is no line break.
        probe = rest or body.split("\n", 1)[0][:120]
        # Strip the anti-quiet phrases before scanning, so each one neutralises only
        # itself: 「不用再问了，保持现状。」 keeps its 保持现状 (a real "nothing to do").
        for k in ANTI_QUIET:
            probe = probe.replace(k, "")
        quiet = any(k in probe for k in QUIET)
        intent = QUIET_LABEL if quiet else "需要你执行"
    first_line = f"{RELAY_HEADING} · {intent} · 非用户本人"
    if not note:
        return f"{first_line}\n\n{BOUNDARY_LINE}\n\n---\n\n{body}"
    return f"{first_line}\n\n**主题** {note}\n\n{BOUNDARY_LINE}\n\n---\n\n{body}"


def quiet_intent(framed):
    """True when a framed relay only tells the target to *take note*.

    A relay exists to make the target change what it does. When the conclusion is
    "nothing further is needed" — an acknowledgement, a question the user already
    answered, a decision *not* to take an action — the target's next move is the
    same as its current one, and the send buys nothing while costing a full run in
    that session plus the user's credits (user, 2026-10-16: 「不需要会话再做任何事情
    的情况，那就不要发消息给会话了吧」). That case is recorded in `journal/`,
    `reports/decisions/` and, when the user should know, `bin/notice.py`.

    Read the intent off the framed first line rather than re-deriving it, so the
    header the target would see and the gate that refused it cannot disagree.
    """
    return QUIET_LABEL in framed.split("\n", 1)[0]


def resolve_cwd(sid):
    """The target's own cwd, or `(None, why)` when it cannot be trusted.

    `session info` is the documented reader, but a session created by
    `future session new` is not in the session list until its first run, so
    `info` answers "Session not found" for exactly the case `--new` produces.
    `session status` does answer for it (it reports the live session, not the
    stored row), so fall back to that before giving up. Never guess from the
    caller's directory: `future run --cwd` defaults to the *caller's* cwd, which
    is how two earlier relays rewrote their target's cwd and workspace.
    """
    rc, out, err = run(["session", "info", sid, "--json"])
    if rc == 0:
        try:
            cwd = json.loads(out).get("cwd")
        except ValueError:
            cwd = None
        if cwd:
            return cwd, ""
    state, ok = read_state(sid)
    if ok:
        cwd = (state or {}).get("cwd")
        if cwd:
            return cwd, ""
        return None, f"session status reports no cwd for {sid}"
    return None, f"cannot read {sid}: {err.strip()[:200]}"


def create_session(repo_cwd, name):
    """`(session_id, "")` for a fresh session in `repo_cwd`, or `(None, why)`.

    A new feature is dispatched into its own session so the work starts without the
    other sessions' history (user, 2026-10-16). `--cwd` is set here rather than
    inherited for the reason in `resolve_cwd`.
    """
    if not repo_cwd or not os.path.isdir(repo_cwd):
        return None, f"--cwd must be an existing directory (got {repo_cwd!r})"
    args = ["session", "new", "--cwd", repo_cwd]
    if name:
        args += ["--name", name]
    args.append("--json")
    rc, out, err = run(args)
    if rc != 0:
        return None, f"session new failed: {err.strip()[:200]}"
    try:
        return json.loads(out)["sessionId"], ""
    except (ValueError, KeyError):
        return None, f"session new reply unparseable: {out[:200]}"


def parse_opt(argv, flag, default=""):
    """Value of `--flag <value>` in argv, or `default`."""
    return argv[argv.index(flag) + 1] if flag in argv else default


DEFERRED_PATH = os.path.join(WATCH, "state", "deferred-sends.jsonl")
DEFERRED_TTL_HOURS = 24

# ── action_class: the one gate an outside event cannot talk its way past ──────
# An external event (see `docs/external-events.md`) carries `action_class`: what the
# turn it woke may do. A label nobody enforces is not a boundary, so this is where it
# binds: only `act` writes. Fail-closed on the value — `observe`, `triage`, an empty
# value and a value this build has never seen are all refusals, because a class an
# adapter invents must not become a permission by default. No flag at all is the
# manual path (a relay the user asked for, with no event behind it) and keeps today's
# behaviour exactly.
ACTION_FLAG = "--action-class"
ACTION_WRITE = "act"
#: Refusal because of the action class. Distinct from 1/2/3/4/5 so a caller can tell
#: "this event may not write" from "the target is busy" or "there is no cwd".
EXIT_ACTION = 6

#: Reserved and no longer returned. The choice-card gate was removed on 2026-11-17
#: (see `choice_pending()`); 7 stays defined so an operator reading an old log can
#: still tell what a refusal was, and so nothing reuses it for a different meaning.
EXIT_CHOICE = 7

# A choice card is a fenced block whose info string is `futureos-choice` (the same
# fence `agent/src/prompt/choice.md` teaches the model to emit). Matching the fence
# rather than the bare word keeps a session that merely *discusses* choice cards from
# being read as one that is waiting on one — but a session that both discusses and
# ends on a card is, correctly, waiting.
CHOICE_FENCE = re.compile(r"^[ \t]*(?:>[ \t]*)*```+[ \t]*futureos-choice\b", re.M)


def has_choice_card(text):
    """`True` when the text carries a `futureos-choice` fence."""
    return bool(text and CHOICE_FENCE.search(text))


def choice_pending(sid):
    """`True` when the target's last assistant turn ended on a choice card.

    **This is a signal, not a block** (user, 2026-11-17). It used to gate every
    relay with exit 7; that rule is revoked. A target parked on a card is one whose
    next step is a question, and what to do about it is a judgement:

    * a **product or direction** decision — what the feature should be, which way to
      take the design, what to publish — belongs to the user, so it goes to
      `reports/needs-you.md` and is not answered here;
    * anything else — an implementation choice, an order of work, whether to also fix
      the small adjacent thing, a question whose answer the repo already settles —
      may be answered in the session exactly like any other question.

    Kept because the classification needs it: a caller that wants to decide *whether*
    to intervene should ask this first, then read the card's title and options.

    Why the fence and not "does it contain the word": every card is emitted as that
    fence, so a fence is positive evidence, while prose about cards is not. Why
    `False` when the transcript cannot be read: an unreadable state must not pass for
    "no question here" — but it also must not block, which is why the fallback is a
    plain `False` on an inconclusive read rather than an error.
    """
    rc, out, _ = run(["session", "transcript", "--session", sid, "--runs", "--json"])
    if rc != 0:
        return False
    try:
        total = int(json.loads(out).get("scannedEntries") or 0)
    except (ValueError, TypeError):
        return False
    if total <= 0:
        return False
    cursor = max(0, total - 4)
    rc, out, _ = run(["session", "transcript", "--session", sid,
                      "--cursor", str(cursor), "--limit", "4", "--json"])
    if rc != 0:
        return False
    try:
        entries = json.loads(out).get("entries") or []
    except (ValueError, TypeError):
        return False
    for e in reversed(entries):
        if e.get("kind") == "assistant":
            return has_choice_card(
                " ".join(b.get("text", "") for b in e.get("blocks", [])
                         if b.get("kind") == "text"))
    return False


def event_action(event_id):
    """The `action_class` the inbox recorded for that event; None when it is not there.

    Read from the inbox rather than trusted from the command line: an agent persuaded
    by a comment can type `--action-class act`, but it cannot change what
    `bin/trigger.py` recorded when the event was accepted. `handled.jsonl` is searched
    too, because an event is normally acked before the turn acts on it.
    """
    import inbox
    for path in (inbox.PENDING, inbox.HANDLED):
        for row in inbox.read_lines(path):
            if row.get("id") == event_id:
                return (row.get("detail") or {}).get("action_class")
    return None


def opt_value(argv, flag, default=None):
    """`--flag <value>`, `default` when the flag is absent, `""` when it has no value.

    `parse_opt` above raises IndexError for a trailing flag; a gate must not crash into
    a traceback when what it is judging is a malformed call.
    """
    if flag not in argv:
        return default
    index = argv.index(flag)
    return argv[index + 1] if index + 1 < len(argv) else ""


def action_refusal(action, event_id=None):
    """One sentence when this call may not write; None when it may.

    `action` is the declared class, or None when the flag was absent; an empty string
    is a value like any other and is refused. `event_id` (from `--event`) makes the
    inbox the authority: its record decides, an id the inbox has never seen is refused
    because it cannot be checked, and a flag contradicting the record is refused
    rather than believed.
    """
    if event_id:
        recorded = event_action(event_id)
        if recorded is None:
            return (f"refused: --event {event_id} is in neither the pending nor the handled "
                    f"inbox, so its action_class cannot be checked (exit {EXIT_ACTION}, "
                    "nothing written)")
        if action is not None and action != recorded:
            return (f"refused: --action-class {action!r} contradicts the event record "
                    f"({event_id} says {recorded!r}); the record wins (exit "
                    f"{EXIT_ACTION}, nothing written)")
        action = recorded
    if action is None:
        return None
    if action != ACTION_WRITE:
        detail = f" (event {event_id})" if event_id else ""
        return (f"refused: action_class={action!r} is read-only{detail}. Only "
                f"{ACTION_WRITE!r} may send a message or open a session; an outside event "
                "at this class can only be acked, recorded in journal/, or escalated "
                f"through bin/notice.py (exit {EXIT_ACTION}, nothing written)")
    return None


def defer(sid, text_file, note, reason):
    """Queue a refused relay so the next wake actually retries it.

    A refusal is *timing*, not a verdict on the message: the target was streaming,
    or the anti-loop guard had no budget left this hour. Either way `send.py` used
    to exit with zero side effects, and the body lived only in whatever file the
    caller happened to write — nobody reads those, so the message silently never
    arrived (docs/gotcha-send.md A21; the 2026-10-17 case was a decision the target
    was still waiting for).

    Recording it here is the fix, and doing it *inside* the refusing paths is what
    makes it reliable: the retry is then the card's job (`turn_prompt._pending_sends`),
    not the operator's memory. Same `(session, file)` is updated in place, so three
    blocked attempts in a row still leave exactly one line to retry.

    Returns the queued row (for the caller's message and for the selftest).
    """
    now = datetime.datetime.now().astimezone()
    row = {
        "ts": now.isoformat(timespec="seconds"),
        "session": sid,
        # An absolute path stays valid no matter which cwd the next wake runs in.
        "file": os.path.abspath(text_file),
        "note": note or "",
        "reason": reason,
        "expires": (now + datetime.timedelta(hours=DEFERRED_TTL_HOURS)).isoformat(timespec="seconds"),
    }
    rows = []
    try:
        with open(DEFERRED_PATH, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue  # a corrupt line must not cost the whole queue
    except OSError:
        rows = []
    key = (row["session"], row["file"])
    kept = [r for r in rows if (r.get("session"), r.get("file")) != key]
    kept.append(row)
    os.makedirs(os.path.dirname(DEFERRED_PATH), exist_ok=True)
    with open(DEFERRED_PATH, "w", encoding="utf-8") as fh:
        for r in kept:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return row


def _queue_key(session, path):
    """Identity of a queued relay: its session plus one body file.

    The path is normalised through `WATCH` because rows written before 2026-10-18
    stored a *relative* path (`state/msg-…-PENDING.md`, hand-appended by the
    operator) while `defer()` stores an absolute one. Comparing the raw strings
    left such a row in place after its relay was delivered — the card then nagged
    about work already done, once per wake, until the TTL expired.
    """
    if not path:
        return (session, "")
    return (session, os.path.abspath(os.path.join(WATCH, path)))


def resolve_deferral(sid, text_file):
    """Drop the queue row for a relay that is now actually sent.

    The other half of `defer`: a row left behind after a successful send keeps the
    next card nagging about work already done, and the card's budget is paid on
    every wake. Best-effort — a queue file that cannot be rewritten must not fail
    a send that already happened.
    """
    target = _queue_key(sid, text_file)
    try:
        with open(DEFERRED_PATH, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError):
        return
    kept = [r for r in rows if _queue_key(r.get("session"), r.get("file")) != target]
    if len(kept) == len(rows):
        return
    try:
        with open(DEFERRED_PATH, "w", encoding="utf-8") as fh:
            for r in kept:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    except OSError:
        pass


def record_dispatch(sid, title, accept, repo, note):
    """Append the dispatch row `--new` just created (see `bin/dispatch.py`).

    Done through that module rather than by writing JSON here: it owns the row shape
    and the `--accept` requirement, and it is the same file the wake card reads.
    """
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import dispatch as dispatch_registry
        dispatch_registry.add(sid, title, accept, repo, note)
        print(f"tracking: {accept}")
    except Exception as error:  # never fail a delivery over the bookkeeping
        print(f"warning: could not record the dispatch ({error}); "
              f"add it with `python3 bin/dispatch.py add --session {sid} --accept \"…\"`")


def main_new(argv):
    """`--new --cwd <repo> [--name <title>] <text-file> [--note …]`: start, then send.

    Kept separate from `main()` because the semantics differ in one way that
    matters: there is no pre-existing session to protect, so the cwd is given
    explicitly instead of resolved. The arguments are re-built explicitly rather
    than filtered, so no flag can be silently dropped on the way through.
    """
    repo_cwd = parse_opt(argv, "--cwd")
    name = parse_opt(argv, "--name")
    note = parse_opt(argv, "--note")
    accept = parse_opt(argv, "--accept")
    intent = parse_opt(argv, "--intent")
    # Refused before anything exists: `--new` is the write that costs the most (a new
    # session starts running), so the class is checked before `session new`. A dry run
    # reports the same verdict from `dry_run_new` instead of returning here.
    refusal = action_refusal(opt_value(argv, ACTION_FLAG), opt_value(argv, "--event"))
    if refusal and "--dry-run" not in argv:
        print(refusal)
        return EXIT_ACTION
    # Every flag that takes a value must be listed here: an unlisted value stays in
    # `positional`, so `--accept "its test passes"` would have been taken as the
    # body file whenever it was written before it (found while dispatching the
    # first tracked session, 2026-10-25).
    known = {"--new", "--cwd", repo_cwd, "--name", name, "--note", note,
             "--accept", accept, "--intent", intent or "",
             ACTION_FLAG, opt_value(argv, ACTION_FLAG) or "",
             "--event", opt_value(argv, "--event") or ""}
    positional = [a for a in argv if a not in known and not a.startswith("--")]
    if not positional:
        print("usage: send.py --new --cwd <repo> [--name <title>] [--accept \"<what closes it>\"] "
              "[--note <topic>] <text-file>")
        return 2
    text_file = positional[0]

    if "--dry-run" in argv:
        return dry_run_new(repo_cwd, name, text_file, accept, note, argv)

    sid, why = create_session(repo_cwd, name)
    if not sid:
        print(f"cannot create the new session: {why}")
        return 1
    print(f"created session {sid} in {repo_cwd}" + (f" \u300c{name}\u300d" if name else ""))
    # Track it before the relay: a session opened here is one this supervisor owes a
    # follow-up on, and the wake card is the only thing that reliably reaches a later
    # turn (user, 2026-10-25: 「请你积极开更多会话……并跟进所有这些会话」). Recording it
    # first means a relay that fails still leaves the row, which is the right way
    # round — an untracked session is the loss, not an extra row.
    if accept:
        record_dispatch(sid, name or "", accept, repo_cwd, note or "")
    else:
        print("note: not tracked (no --accept) — nothing will re-check this session "
              "on a later wake; pass --accept \"<what result closes it>\"")
    # From here it is an ordinary relay: the session is idle, has no relay history,
    # and is not a goal worker, so it goes through the same framing, guard
    # accounting and logging as any other message.
    forwarded = [sid, text_file]
    if note:
        forwarded += ["--note", note]
    if intent:
        forwarded += ["--intent", intent]
    if "--force" in argv:
        forwarded.append("--force")
    if "--wait" in argv:
        forwarded.append("--wait")
    return main(forwarded)


def deliver(log, timeout, sid, cwd, framed_file):
    """Run the relay in-process and record its exit code. No shell, no `timeout`.

    The previous spelling built a bash one-liner with `timeout <secs> <future> run …
    "$(cat <file>)"`. Two independent things broke it on Windows (2026-10-21):

      * `timeout` is not usable from this Git Bash — `/usr/bin/timeout` exists but
        reports `Permission denied` (exit 126), so the run never started;
      * the `--cwd` value went through `json.dumps` and then bash's double-quoted
        parsing, which ate the backslashes (`C:Usersunmer.futurebinfuture.EXE`,
        exit 127) — one earlier relay died this way and nobody noticed either.

    Both failures happen *after* `send.py` has printed `sent`, which is the whole
    problem: a relay that never left the machine looked exactly like a delivered
    one, and `state/deferred-sends.jsonl` had already been cleared. Doing the run
    here removes the shell from the path (argument list, not a command line) and
    the timeout moves to `subprocess.run(timeout=…)`, which needs nothing external.
    """
    args = [FUTURE, "run", "--session", sid, "--cwd", cwd,
            open(framed_file, encoding="utf-8").read()]
    os.makedirs(os.path.dirname(log), exist_ok=True)
    rc = 1
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(f"=== relay {time.strftime('%Y-%m-%d %H:%M:%S')} session={sid} timeout={timeout}s ===\n")
        fh.flush()
        try:
            p = subprocess.run(args, stdout=fh, stderr=fh, timeout=timeout)
            rc = p.returncode
        except subprocess.TimeoutExpired:
            fh.write(f"relay timed out after {timeout}s\n")
            rc = 124
        except FileNotFoundError as exc:
            # The one failure whose cause is never in the message: a `make install`
            # renames the live binaries to `.old-<stamp>` and copies the new build
            # in afterwards, so for the whole install — and permanently, if the
            # build fails — the path below is simply absent. Plain "No such file or
            # directory" sends the reader looking at the session id instead.
            hint = ""
            if not os.path.exists(FUTURE):
                hint = (f" {FUTURE} does not exist: a `make install` may be running, "
                        f"or one may have failed after renaming the old binary. "
                        f"Recover from {FUTURE}.old-* or target/release/future.exe.")
            fh.write(f"relay could not start ({type(exc).__name__}: {exc}){hint}\n")
            rc = 127
        except Exception as exc:  # noqa: BLE001 — the log is the only witness
            fh.write(f"relay could not start ({type(exc).__name__}: {exc})\n")
            rc = 127
        fh.write(f"exit:{rc}\n")
    return rc


def log_tail(log, limit=600):
    try:
        with open(log, encoding="utf-8", errors="replace") as fh:
            return fh.read()[-limit:].strip()
    except OSError:
        return ""


def spawn_delivery(log, timeout, sid, cwd, framed_file):
    """Start `deliver` in a detached child, then say whether it really started.

    Detached for the same reason `liveness.start_watchd` is: `start_new_session` is
    POSIX-only and silently ignored on Windows, so a child started that way inherits
    the caller's console and dies with it (docs/gotcha-tools.md D29).

    The return value is the point: the old code returned success unconditionally, so
    the caller could not tell "delivered" from "never left the machine". This waits a
    few seconds — long enough for an immediate failure like `command not found`, short
    enough not to hold the turn — and reports what actually happened.
    """
    kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        # `getattr`: the selftest swaps `subprocess` for a fake that only needs
        # DEVNULL/run/Popen, and a missing constant must not turn into an AttributeError
        # on the relay path (it did, in the first version of this function).
        kwargs["creationflags"] = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                                   | getattr(subprocess, "DETACHED_PROCESS", 0))
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--deliver",
         log, str(timeout), sid, cwd, framed_file], **kwargs)
    deadline = time.time() + float(SPAWN_CHECK_SECONDS)
    while time.time() < deadline:
        if proc.poll() is not None:
            return proc.returncode
        time.sleep(0.2)
    return None  # still running: the run is in flight, which is what we want


#: Every flag this script accepts. A flag that is not here is an **error**, not noise:
#: silently dropping `--action-class observe` is how a one-line test injection became a
#: real send — a copy without the gate read it as an unknown word and did exactly what it
#: would have done anyway. argparse does the judging, because it is strict by default and
#: a second hand-rolled scanner is precisely what caused that bug.
VALUE_FLAGS = ("--timeout", "--note", "--intent", "--cwd", "--name", "--accept",
               "--action-class", "--event")
BOOL_FLAGS = ("--force", "--wait", "--new", "--dry-run")
USAGE = ("send.py <session-id> <text-file> [flags] | send.py --new --cwd <repo> "
         "[--name <title>] [--accept \"<what closes it>\"] [--note <topic>] <text-file>")
#: How much of the body a dry run prints. Enough to recognise the message, short of
#: turning the terminal into a second copy of the body.
DRY_BODY_LINES = 5


def strict_argv(argv):
    """`(2, message)` when argv names a flag this script does not define, else `None`.

    `parse_args`, never `parse_known_args`: an unrecognised `--x` must fail loudly. The
    parsed values are thrown away — what is being checked is the vocabulary, not the
    parse (the hand-rolled reader below stays as it is, so no existing refusal changes).
    """
    parser = argparse.ArgumentParser(add_help=False, prog="send.py", usage=USAGE)
    for flag in VALUE_FLAGS:
        parser.add_argument(flag, nargs="?", default=None)
    for flag in BOOL_FLAGS:
        parser.add_argument(flag, action="store_true")
    parser.add_argument("rest", nargs="*")
    try:
        # argparse reports to stderr and exits; swallow that copy so the caller sees one
        # usage line, on stdout, with the reason — a wake's tool result is stdout.
        with contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(argv)
    except SystemExit:
        return (2, f"{USAGE}\nunrecognised flag — nothing was sent")
    return None


def _preview(text):
    lines = text.splitlines()
    shown = [f"    {line}" for line in lines[:DRY_BODY_LINES]]
    if len(lines) > DRY_BODY_LINES:
        shown.append(f"    … ({len(lines) - DRY_BODY_LINES} more line(s))")
    return f"{len(lines)} line(s):\n" + "\n".join(shown)


def _report(rows, verdict):
    """Print the walk and the verdict. `rows` is (gate, observed, outcome)."""
    print("dry run — nothing is sent, created, queued or recorded")
    width = max(len(name) for name, _, _ in rows)
    for name, observed, outcome in rows:
        print(f"  {name.ljust(width)} : {observed}" + (f"  → {outcome}" if outcome else ""))
    print(f"  verdict{' ' * (width - 7)} : {verdict}")


def dry_run_send(argv):
    """Walk `main()`'s gates in its order, print what each decides, and send nothing.

    Exit 0 even when a gate would refuse: the job of a dry run is to finish the
    reasoning, not the send. The verdict names the gate and the code the real call
    would end with — `selftest_send.py` checks the two agree, because a dry run that
    disagrees with the real path is worse than none.
    """
    sid, text_file = argv[0], argv[1]
    if not os.path.isfile(text_file):
        print(f"no such body file: {text_file}")
        return 2
    note = parse_opt(argv, "--note")
    intent = parse_opt(argv, "--intent", None)
    forced = "--force" in argv
    declared = opt_value(argv, ACTION_FLAG)
    event_id = opt_value(argv, "--event")

    rows, verdict = [], (0, "WOULD SEND (1 relay) — nothing was sent")
    rows.append(("target", sid, ""))

    refusal = action_refusal(declared, event_id)
    rows.append(("action_class", declared if declared is not None else
                 (f"from {event_id}" if event_id else "not declared"),
                 f"WOULD REFUSE (exit {EXIT_ACTION})" if refusal else "passes"))

    text = frame(open(text_file, encoding="utf-8").read(), sid, note, intent)
    quiet = quiet_intent(text)
    rows.append(("content", _preview(text), ""))
    rows.append(("intent", QUIET_LABEL if quiet else "action",
                 f"WOULD REFUSE (exit 5)" if quiet and not forced else "passes"))

    state, _known = read_state(sid)
    cwd, why = resolve_cwd(sid)
    rows.append(("cwd", cwd if cwd else (why or "unreadable"),
                 "passes" if cwd else "WOULD REFUSE (exit 1)"))
    owned, goal_why = (False, "")
    if SKIP_GOAL_SESSIONS and sid != supervisor_session():
        owned, goal_why = goal_owned(sid, state, extra_roots=[cwd] if cwd else [])
    rows.append(("goal worker", (goal_why or "yes") if owned else "no",
                 "WOULD REFUSE (exit 4)" if owned and not forced else "passes"))
    mid_run = busy(state)
    rows.append(("mid-run", {True: "yes", False: "no", None: "unreadable"}.get(mid_run, "?"),
                 "WOULD DEFER (exit 3)" if mid_run and not forced else "passes"))

    # `guard.py check` walks every recent session, so on a large install it can take a
    # while and may time out. A guard that cannot answer must not crash the walk: say so
    # and let the verdict stay "unknown there", because the real call will ask again.
    try:
        grc, gout, gerr = run_py([os.path.join(WATCH, "bin", "guard.py"), "check", sid])
        guard_said = (gout or gerr).strip()[:160] or "(no output)"
        rows.append(("guard quota", guard_said,
                     "WOULD DEFER (exit 1)" if grc != 0 and not forced else "passes"))
    except Exception as error:  # noqa: BLE001 - any failure here is "could not answer"
        rows.append(("guard quota", f"could not be evaluated ({type(error).__name__})",
                     "unknown — the real call asks again"))

    # First gate that would not pass, in `main()`'s order, is the verdict.
    order = ["action_class", "intent", "cwd", "goal worker", "mid-run", "guard quota"]
    by_name = {name: outcome for name, _, outcome in rows}
    for name in order:
        if by_name.get(name, "").startswith("WOULD"):
            verdict = (int(by_name[name].split("exit ")[1].rstrip(")")), f"WOULD REFUSE by {name}")
            break
    else:
        verdict = (0, "WOULD SEND (1 relay) — nothing was sent")
    _report(rows, verdict[1]
            + ("" if verdict[0] == 0 else f" (exit {verdict[0]})"))
    return 0


def dry_run_new(repo_cwd, name, text_file, accept, note, argv):
    """The `--new` half: the session it would create is never created."""
    if not os.path.isfile(text_file):
        print(f"no such body file: {text_file}")
        return 2
    declared = opt_value(argv, ACTION_FLAG)
    event_id = opt_value(argv, "--event")
    refusal = action_refusal(declared, event_id)
    text = frame(open(text_file, encoding="utf-8").read(), "", note, parse_opt(argv, "--intent", None))
    rows = [("target", f"new session in {repo_cwd or '(no --cwd)'}"
             + (f" named {name!r}" if name else ""),
             "passes" if repo_cwd and os.path.isdir(repo_cwd) else "WOULD REFUSE (exit 1)"),
            ("action_class", declared if declared is not None else
             (f"from {event_id}" if event_id else "not declared"),
             f"WOULD REFUSE (exit {EXIT_ACTION})" if refusal else "passes"),
            ("tracking", f"dispatch row (accept: {accept!r})" if accept else "none (no --accept)", ""),
            ("content", _preview(text), "")]
    verdict = f"WOULD CREATE AND SEND (1 session, 1 relay) — nothing was created"
    if refusal:
        verdict = f"WOULD REFUSE by action_class (exit {EXIT_ACTION})"
    elif not (repo_cwd and os.path.isdir(repo_cwd)):
        verdict = "WOULD REFUSE by cwd (exit 1)"
    _report(rows, verdict)
    return 0


def main(argv):
    if argv[:1] == ["--deliver"]:
        # Internal: the detached child that actually performs the relay.
        _log, _timeout, _sid, _cwd, _framed = argv[1:6]
        return 0 if deliver(_log, int(_timeout), _sid, _cwd, _framed) == 0 else 1
    if argv[:1] in (["-h"], ["--help"], ["help"]):
        print(__doc__)
        return 0
    # Before anything is read: a flag this script does not define is an error. See
    # `strict_argv` for why a silently ignored `--action-class` was a real incident.
    bad = strict_argv(argv)
    if bad:
        print(bad[1])
        return bad[0]
    if "--new" in argv:
        return main_new(argv)
    if len(argv) < 2:
        print(__doc__)
        return 2
    # A dry run answers "what would happen" without any of it happening; it is also the
    # only safe way to test an injected message, since it cannot deliver one.
    if "--dry-run" in argv:
        return dry_run_send(argv)
    sid, text_file = argv[0], argv[1]
    timeout = 1800
    note = ""
    intent = None
    wait = "--wait" in argv
    if "--timeout" in argv:
        timeout = int(argv[argv.index("--timeout") + 1])
    if "--note" in argv:
        note = argv[argv.index("--note") + 1]
    if "--intent" in argv:
        intent = argv[argv.index("--intent") + 1]

    # The action gate runs before everything else that could touch the target: no
    # session lookup, no guard record, no deferred row, no send budget. An outside
    # event's `observe` must be a dead end, not a slow path.
    refusal = action_refusal(opt_value(argv, ACTION_FLAG), opt_value(argv, "--event"))
    if refusal:
        print(refusal)
        return EXIT_ACTION

    # The awareness gate comes next and also touches nothing: no session lookup, no
    # guard record, no send budget. Refusing *is* the point — the target has
    # nothing to do, so the message must not become a run in its context.
    text = frame(open(text_file, encoding="utf-8").read(), sid, note, intent)
    if quiet_intent(text) and "--force" not in argv:
        print(f"refused: this relay asks {sid} to do nothing (intent = {QUIET_LABEL}). "
              "A send would start a run there and spend the user's credits to say "
              "'take note'. Record it in journal/ and reports/decisions/ instead "
              "(use bin/notice.py when the user should know); the pending event "
              "still gets acked. Pass --force only for a real stop order — when the "
              "target is already acting and must be interrupted.")
        return 5

    # The choice-card gate that stood here is gone (user, 2026-11-17): a target whose
    # last turn ended on a choice card is no longer refused. Whether to answer it is
    # one judgement, not one prohibition — a product/direction decision goes to
    # reports/needs-you.md, anything else may be answered in the session. The
    # detector (`choice_pending()`) stays for callers that want to classify first.

    rc, out, err = run(["session", "info", sid, "--json"])
    log = os.path.join(LOGDIR, f"send-{sid}-{time.strftime('%H%M%S')}.log")
    cwd, why = resolve_cwd(sid)
    if not cwd or not os.path.isdir(cwd):
        print(f"cannot resolve the target's own cwd ({why or cwd!r}); refusing to send "
              "(a wrong --cwd would rewrite the session's cwd and workspace)")
        return 1

    # Both guards come before the quota check: a refused relay must not consume
    # the target's send budget, and the operator should see the reason without a
    # reassuring `guard: OK` above it.
    state, _known = read_state(sid)
    if SKIP_GOAL_SESSIONS and sid != supervisor_session():
        owned, why = goal_owned(sid, state, extra_roots=[cwd])
        if owned and "--force" not in argv:
            print(f"refused: {sid} was started by `future goal` ({why}); not sending. "
                  "Goal workers are driven by their own control plane, and the user "
                  "asked for no relay traffic to reach them. Record the finding in "
                  "journal/reports instead, or pass --force for a real stop order.")
            return 4
    mid_run = busy(state)
    if mid_run and "--force" not in argv:
        # Not an error in the message, an error in the *timing*: say what to do.
        defer(sid, text_file, note, "target mid-run")
        print(f"deferred: {sid} is still mid-run; not sending now. The relay would "
              "answer a state the target has already moved past, and it would only "
              "be read after the run in flight. Queued in state/deferred-sends.jsonl "
              "so the next wake retries it; the pending event stays open. Pass "
              "--force for a real stop order.")
        return 3

    grc, gout, gerr = run_py([os.path.join(WATCH, "bin", "guard.py"), "check", sid])
    # Show the verdict, and the reason when there is one: a blank `guard:` line
    # (empty stdout from a crashing or misdispatched check) must never be the
    # only thing the operator sees on a refusal.
    print(f"guard: {(gout or gerr).strip()[:300]}")
    if grc != 0 and "--force" not in argv:
        defer(sid, text_file, note, f"guard blocked (exit {grc})")
        print("blocked by the anti-loop guard "
              f"(exit {grc}); queued so the next wake retries it once the send "
              "window rolls. Pass --force only if this is a real correction.")
        return 1

    framed_file = os.path.join(WATCH, "state", "relay-out.txt")
    os.makedirs(os.path.dirname(framed_file), exist_ok=True)
    with open(framed_file, "w", encoding="utf-8") as fh:
        fh.write(text)
    if wait:
        rc = deliver(log, timeout, sid, cwd, framed_file)
        if rc != 0:
            defer(sid, text_file, note, f"relay failed (exit {rc})")
            print(f"relay FAILED (exit {rc}) — {sid} did not receive this message; "
                  f"queued in state/deferred-sends.jsonl.\n{log_tail(log)}")
            return 2
    else:
        early = spawn_delivery(log, timeout, sid, cwd, framed_file)
        if early is not None and early != 0:
            # A relay that dies immediately did not deliver anything: say so, keep the
            # message queued, and do not spend the target's send budget on it.
            defer(sid, text_file, note, f"relay failed (exit {early})")
            print(f"relay FAILED (exit {early}) — {sid} did not receive this message; "
                  f"queued in state/deferred-sends.jsonl.\n{log_tail(log)}")
            return 2
    run_py([os.path.join(WATCH, "bin", "guard.py"), "record", sid, note or "send.py"])
    resolve_deferral(sid, text_file)
    progress = "" if wait else " (delivery running in the background)"
    print(f"sent to {sid} (cwd kept = {cwd}){progress}; log {log}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))