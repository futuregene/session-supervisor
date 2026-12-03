#!/usr/bin/env python3
"""Peek at another session cheaply, then escalate depth only if needed.

Why this exists: a bare `future session transcript --session <id>` is *not*
bounded. Measured 2026-10-15 on a 600-entry session:

    bare                         250,224 B   (2,499 lines)
    --limit 3 --truncate 300         921 B
    --limit 1 --truncate 400         236 B
    --runs                         1,126 B

So the default read was ~270x more than the turn needed. Every byte here is
replayed into the supervisor's context, so this script makes the *cheap* read
the default and the expensive one an explicit, deliberate step:

  peek.py <session-id>              # metadata (--runs) + last 3 records, ~1 KB
  peek.py <session-id> --more       # last 10 records, wider truncation
  peek.py <session-id> --grep "PR #"  # only blocks matching a pattern
  peek.py <session-id> --full       # escape hatch: whole transcript (prints a size warning)

Progressive path: peek -> --more -> --grep <specific thing> -> --full (rare).
Never start with --full.
"""
import json
import os
import re
import subprocess
import sys

# Locating `future`/`python3`: discovery, not a hardcoded Homebrew path (see toolpath.py).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from toolpath import future_exe, tool_path, utf8_stdout  # noqa: E402

FUTURE = future_exe()


NOT_FOUND = "session not found"
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def run(args, timeout=120):
    env = dict(os.environ)
    env["PATH"] = tool_path()
    p = subprocess.run([FUTURE] + args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env)
    # `session transcript` prints "session not found" and still exits 0, so a bad id
    # used to read as "of 0 total" — indistinguishable from an empty session.
    # 2026-12-04: `peek fe07090f` reported 0 records for a session with 170+; the CLI
    # needs the FULL uuid, while `session status` accepts a prefix. Never fail silently.
    if NOT_FOUND in p.stdout:
        sys.exit(f"peek: {NOT_FOUND} for {args[args.index('--session') + 1]!r} "
                 "(the CLI needs a full uuid; a stale id also lands here)")
    return p.stdout


def resolve_sid(sid):
    """Accept a uuid prefix the way `session status` does, instead of asking the
    caller to remember which subcommand resolves prefixes."""
    if UUID_RE.fullmatch(sid):
        return sid
    out = run(["session", "list", "--json"], timeout=180)
    try:
        data = json.loads(out)
    except ValueError:
        sys.exit(f"peek: cannot resolve {sid!r} — `session list --json` was not JSON")
    rows = data if isinstance(data, list) else next(
        (v for v in data.values() if isinstance(v, list)), [])
    hits = sorted({str(r.get("sessionId") or r.get("session_id") or r.get("id"))
                   for r in rows if isinstance(r, dict)
                   and str(r.get("sessionId") or r.get("session_id") or r.get("id") or "").startswith(sid)})
    if len(hits) == 1:
        return hits[0]
    if not hits:
        sys.exit(f"peek: no session matches {sid!r}")
    sys.exit(f"peek: {sid!r} is ambiguous: " + ", ".join(hits))


def total_entries(sid):
    """Cheap: `--counts` scans the whole session but prints only a distribution."""
    out = run(["session", "transcript", "--session", sid, "--select", "all", "--counts"])
    m = re.search(r"nextCursor=(\d+)", out)
    return int(m.group(1)) if m else 0


def main(argv):
    # Chinese labels below are printed to whatever pipe captured us; on Windows the
    # default encoding is cp936 and the escape text became a UnicodeEncodeError
    # instead of output (2026-10-20). UTF-8 unconditionally.
    utf8_stdout()
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    sid = resolve_sid(argv[0])
    rest = argv[1:]
    g = None
    if "--grep" in rest:
        g = rest[rest.index("--grep") + 1]

    def t(extra):
        return run(["session", "transcript", "--session", sid] + extra)

    def tail(n, trunc):
        """The LAST n records. `--cursor`/`--limit` walk *forward* from the start,
        so `--limit n` alone returns the OLDEST records — you must start at
        total-n. (scan.py does the same for last_assistant_text.)"""
        total = total_entries(sid)
        start = max(0, total - n)
        return t(["--cursor", str(start), "--limit", str(n), "--truncate", str(trunc)]), total

    # 1. Always cheap: run ledger (status / duration / error per run).
    meta = t(["--runs"])
    print("=== run ledger (cheap) ===")
    print(meta.rstrip())
    print()

    # 2. Then one shallow page, or the targeted read the caller actually asked for.
    if "--full" in rest:
        out = t([])
        print(f"=== FULL transcript ({len(out.encode())} B — you asked for it) ===")
        print(out.rstrip())
        return 0
    if g:
        out = t(["--grep", g, "--limit", "5", "--truncate", "400"])
        print(f"=== records matching {g!r} ===")
        print(out.rstrip())
        return 0
    if "--more" in rest:
        out, total = tail(10, 600)
        label = "last 10 records"
    else:
        out, total = tail(3, 300)
        label = "last 3 records (use --more / --grep <what> / --full to escalate)"
    print(f"=== {label} — of {total} total ===")
    print(out.rstrip())
    print(f"\n[peek: {len(meta.encode()) + len(out.encode())} B read]")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))