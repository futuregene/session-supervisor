#!/usr/bin/env python3
"""Pin `rescue_commits.py`'s two judgements: "already on the remote" and "which remote".

Why this exists (2026-11-24). The script decided "already on the remote" with
`merge-base --is-ancestor` alone, while `AGENTS.md` («顺手保命») had long taught the
opposite judgement: this repo's workflow is "freeze a branch, merge it with
`--squash`", which replaces N commits with one new commit on main. The original
commits then stop being *ancestors* of any remote branch, so branches whose content
was fully in main were reported `would push` — 27 of them on 2026-11-21, burying the
one branch that really was unmerged. A report that cries wolf 27 times is a report
nobody reads.

Two scenarios, built in a throwaway repo, whose *preconditions* are asserted so the
test cannot pass for the wrong reason:

  1. **squash** — a branch was merged with `git merge --squash` and main then moved
     on. Precondition: that branch's tip is NOT an ancestor of `origin/main` (so only
     the content-containment path can exclude it). Assertion: it is not reported
     `would push`, and it is reported `contained` naming the ref that decided it.
  2. **really unmerged** — a branch holds a commit main never saw. Precondition: the
     script does print `would push` lines at all (scenario 2 shares the code path, so
     a "report nothing" implementation fails 2 as well as 1). Assertion: it is.

Plus the remote choice: `--remote` must default to the branch's upstream, not to the
first line of `git remote` (alphabetical — which on this deployment is the mirror).
The repo carries a decoy remote that sorts before `origin`; the assertions are that
`git remote` really does list the decoy first (precondition) and that the chosen
remote is still `origin` (upstream), and that a branch with no upstream falls back
with the fallback printed rather than silently.
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "rescue_commits.py")

fails = []


def check(name, got, want):
    ok = got == want
    print(f"{'ok  ' if ok else 'FAIL'} {name}: got={got!r} want={want!r}")
    if not ok:
        fails.append(name)


def check_true(name, cond, detail=""):
    ok = bool(cond)
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f": {detail}" if detail else ""))
    if not ok:
        fails.append(name)


def sh(cwd, *args, check_rc=True):
    p = subprocess.run(
        ["git", "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if check_rc and p.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed in {cwd}: {p.stderr.strip()}")
    return p


def commit(repo, path, text, message):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True) if os.path.dirname(full) else None
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)
    sh(repo, "add", "-A")
    sh(repo, "-c", "user.name=selftest", "-c", "user.email=selftest@example.invalid", "commit", "-q", "-m", message)


def build(tmp):
    """A repo with: one squash-merged branch, one really-unmerged branch, two remotes."""
    origin = os.path.join(tmp, "origin.git")
    mirror = os.path.join(tmp, "aaa-mirror.git")
    work = os.path.join(tmp, "work")
    sh(tmp, "init", "-q", "--bare", origin)
    sh(tmp, "init", "-q", "--bare", mirror)
    sh(tmp, "init", "-q", "-b", "main", work)
    sh(work, "remote", "add", "aaa-mirror", mirror)   # sorts before origin in `git remote`
    sh(work, "remote", "add", "origin", origin)

    commit(work, "README.md", "base\n", "base")
    sh(work, "push", "-q", "origin", "main")

    # 1. a branch merged by squash, then main moves on one more commit
    sh(work, "checkout", "-q", "-b", "feat/squashed")
    commit(work, "alpha.py", "VALUE = 1\n", "alpha")
    commit(work, "alpha.py", "VALUE = 1\nOTHER = 2\n", "alpha again")
    squashed_tip = sh(work, "rev-parse", "HEAD").stdout.strip()
    sh(work, "checkout", "-q", "main")
    sh(work, "merge", "-q", "--squash", "feat/squashed")
    sh(work, "-c", "user.name=selftest", "-c", "user.email=selftest@example.invalid", "commit", "-q", "-m", "squash feat/squashed")
    commit(work, "beta.py", "BETA = 1\n", "beta: main moves on")
    sh(work, "push", "-q", "origin", "main")
    sh(work, "fetch", "-q", "origin")

    # 2. a branch with a commit main never saw, tracking origin (so the upstream path is real)
    sh(work, "checkout", "-q", "-b", "feat/real", "main")
    commit(work, "gamma.py", "GAMMA = 1\n", "gamma: not merged anywhere")
    real_tip = sh(work, "rev-parse", "HEAD").stdout.strip()
    sh(work, "config", "branch.feat/real.remote", "origin")
    sh(work, "config", "branch.feat/real.merge", "refs/heads/feat/real")

    # 3. a branch with no upstream at all, for the explicit-fallback path
    sh(work, "checkout", "-q", "-b", "feat/no-upstream", "main")
    commit(work, "delta.py", "DELTA = 1\n", "delta: no upstream configured")
    sh(work, "checkout", "-q", "main")
    return work, squashed_tip, real_tip


def run_rescue(work, *extra):
    p = subprocess.run(
        [sys.executable, SCRIPT, "--repo", work, *extra],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return p.returncode, p.stdout, p.stderr


def would_push_lines(stdout):
    return [ln for ln in stdout.splitlines() if ln.startswith("would push")]


def main():
    with tempfile.TemporaryDirectory() as tmp:
        work, squashed_tip, real_tip = build(tmp)

        # preconditions — without these the assertions below prove nothing
        first_remote = sh(work, "remote").stdout.split("\n")[0].strip()
        check("precondition: `git remote` lists the decoy first", first_remote, "aaa-mirror")
        anc = sh(work, "merge-base", "--is-ancestor", squashed_tip, "refs/remotes/origin/main", check_rc=False)
        check_true(
            "precondition: the squash-merged tip is NOT an ancestor of origin/main",
            anc.returncode != 0,
            f"exit={anc.returncode} (0 would make scenario 1 pass on the old judgement)",
        )
        mt = sh(work, "rev-parse", "refs/remotes/origin/main^{tree}").stdout.strip()
        merged = sh(work, "merge-tree", "--write-tree", "refs/remotes/origin/main", squashed_tip).stdout.split("\n")[0].strip()
        check("precondition: merging that tip into origin/main reproduces origin/main's tree", merged, mt)

        rc, out, err = run_rescue(work)
        check("rescue exits 0", rc, 0)
        lines = would_push_lines(out)
        names = " ".join(lines)

        check_true("scenario 2: the really-unmerged branch IS reported would push", "feat/real" in names, names or "(no would-push lines)")
        check_true("scenario 1: the squash-merged branch is NOT reported would push", "feat/squashed" not in names, names)
        check_true("scenario 1: it is reported `contained`, naming the deciding ref",
                   any(ln.startswith("contained") and "feat/squashed" in ln and "refs/remotes/origin/main" in ln
                       for ln in out.splitlines()),
                   "\n".join(ln for ln in out.splitlines() if "feat/squashed" in ln))
        check_true("scenario 1: the squashed branch's exact sha is not offered for push either",
                   squashed_tip[:9] not in names, names)

        # remote choice: upstream wins over the alphabetically-first remote
        real_line = next((ln for ln in lines if "feat/real" in ln), "")
        check_true("upstream branch pushes to origin, not to the decoy remote",
                   "→ origin" in real_line and "aaa-mirror" not in real_line, real_line)
        # ... and a branch with no upstream says so instead of silently picking one
        bare_line = next((ln for ln in lines if "feat/no-upstream" in ln), "")
        check_true("a branch with no upstream prints the fallback",
                   "fallback" in bare_line and "aaa-mirror" in bare_line, bare_line)

        # the report must be honest about what was compared, not imply a full-table scan
        check("summary counts what it found", "contained" in out and "would push" in out, True)

    print("selftest_rescue: ALL PASS" if not fails else f"selftest_rescue: FAILED {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
