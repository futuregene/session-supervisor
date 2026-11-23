#!/usr/bin/env python3
"""Rescue branches whose tip exists only on this machine.

Why this exists
---------------
A finished piece of work repeatedly lived only as a local branch in a
`<repo>/.worktrees/` checkout while the session that made it was ending:

  * one commit stayed reachable only through `git rev-parse --verify` — no ref
    pointed at it, so one `git gc --prune` would have lost it;
  * several branches were unpushed when their sessions stopped, and one of them
    was the firmware already flashed on the board.

Which branches and which repo is deployment detail, recorded in `journal/` and
`.future/memory/`, not here.

A session ending removes its worktree, so "the branch is local" plus "the
session stopped" is a loss waiting to happen. Pushing a branch is the cheapest
irreversible-free safety net we have: it never rewrites history and the ref can
be deleted again in one command.

What it does
------------
For every branch in `refs/heads` (except protected names), decide whether its
work is already on *some* remote branch. Then, with `--push`, push it to that
remote — but never with `--force`, and never when the remote already has that
branch name at a different sha (that is a divergence a human should look at, not
something to overwrite).

"Already on the remote" is **containment, not ancestry** (fixed 2026-11-24)
-------------------------------------------------------------------------
The first version asked only `merge-base --is-ancestor`: "is this sha an
ancestor of some remote branch?". This repo's workflow is "freeze a branch,
merge it with `git merge --squash`", and a squash replaces N commits with one
new commit on the default branch. The originals then stop being ancestors of
anything, so **branches whose content was fully in main were reported
`would push`** — 27 of them on 2026-11-21, burying the single branch that really
was unmerged. That is worse than noise: it teaches the reader to distrust the
whole report.

Ancestry is kept (it is the cheap, exact case — equal or fast-forwarded tips),
and the fallback asks the question the merge actually asks: merging the branch
into a remote branch yields *that remote branch's own tree*, i.e. nothing of the
branch is missing from it. `git merge-tree --write-tree <remote-ref> <sha>` is
what computes that without touching any worktree.

The fallback is deliberately **not** a scan of every remote branch: the same-name
remote ref first, then that remote's default branch
(`refs/remotes/<remote>/HEAD`, i.e. main/master/dev-*). Every report line names
the ref it was decided against, so nobody reads the result as an exhaustive
comparison.

`--remote` defaults to the branch's **own upstream** (`branch.<name>.remote`),
not to the first line of `git remote` — that is alphabetical, and on this
deployment it is the mirror, so a bare `--push` aimed the branches at the wrong
host while `AGENTS.md` warned about exactly that. With no upstream configured it
falls back to the first configured remote and **prints that it did**.

Read-only unless `--push` is given.
"""
from __future__ import annotations

import argparse
import subprocess
import sys

# Pushing to a shared branch is a different decision (POLICY.md §B); these are
# reported, never pushed.
PROTECTED = ("main", "master", "dev", "dev-huichen", "gh-pages")


def git(repo: str, *args: str) -> tuple[int, str, str]:
    p = subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def local_branches(repo: str) -> list[tuple[str, str]]:
    code, out, err = git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    if code != 0:
        raise SystemExit(f"cannot list branches in {repo}: {err}")
    rows = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            rows.append((parts[0], parts[1]))
    return rows


def remote_remotes(repo: str) -> list[tuple[str, str]]:
    """(remote, remote_branch) pairs we have refs for locally."""
    code, out, _ = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/remotes")
    pairs = []
    if code != 0:
        return pairs
    for ref in out.splitlines():
        if ref.endswith("/HEAD"):
            continue
        remote, _, branch = ref.partition("/")
        if branch:
            pairs.append((remote, branch))
    return pairs


def candidate_refs(repo: str, branch: str, remotes: list[tuple[str, str]]) -> list[str]:
    """Remote refs worth testing for content-containment, most specific first.

    The same-name ref first (it is what the branch is meant to become), then each
    remote's default branch. Lone `dev-*` refs are appended as a last resort: a
    deployment can put the integration work there, and a branch that is contained
    in it is contained in something we can see.
    """
    cands: list[str] = []

    def add(ref: str) -> None:
        if ref not in cands:
            cands.append(ref)

    for remote, rbranch in remotes:
        if rbranch == branch:
            add(f"refs/remotes/{remote}/{rbranch}")
    for remote in dict.fromkeys(r for r, _ in remotes):
        _, head, _ = git(repo, "symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD")
        if head:
            add(head)
        for name in ("main", "master"):
            add(f"refs/remotes/{remote}/{name}")
        code, out, _ = git(repo, "for-each-ref", "--format=%(refname)", f"refs/remotes/{remote}/")
        if code == 0:
            for ref in out.splitlines():
                tail = ref.rsplit("/", 1)[-1]
                if tail.startswith("dev"):
                    add(ref)
    existing = []
    for ref in cands:
        code, _, _ = git(repo, "rev-parse", "--verify", "--quiet", ref)
        if code == 0:
            existing.append(ref)
    return existing


def tree_contained(repo: str, remote_ref: str, sha: str) -> bool:
    """True when merging `sha` into `remote_ref` reproduces `remote_ref`'s tree.

    That is the question a squash merge leaves behind: the commits are gone, the
    content is in. On a conflict `merge-tree` still writes a tree (exit 1, markers
    in it), so the tree comparison — not the exit code — decides.
    """
    code, theirs, _ = git(repo, "rev-parse", f"{remote_ref}^{{tree}}")
    if code != 0 or not theirs:
        return False
    _, out, _ = git(repo, "merge-tree", "--write-tree", remote_ref, sha)
    merged = out.splitlines()[0].strip() if out.strip() else ""
    return bool(merged) and merged == theirs


def is_on_remote(repo: str, branch: str, sha: str, remotes: list[tuple[str, str]]):
    """(how, label, refs tested) where `how` is "ancestor" / "content" / "" (not there).

    `label` names the ref that decided it, because "contained in origin/main" and
    "ancestor of origin/dev-x" are different claims and the report must not blur
    them. `refs tested` is empty for the ancestry case: nothing was compared.
    """
    for remote, rbranch in remotes:
        ref = f"refs/remotes/{remote}/{rbranch}"
        code, _, _ = git(repo, "merge-base", "--is-ancestor", sha, ref)
        if code == 0:
            return "ancestor", f"ancestor of {ref}", []
    tested = candidate_refs(repo, branch, remotes)
    for ref in tested:
        if tree_contained(repo, ref, sha):
            return "content", f"squash-equivalent to {ref}", tested
    return "", "", tested


def remote_sha(repo: str, remote: str, branch: str) -> str:
    code, out, _ = git(repo, "ls-remote", "--heads", remote, f"refs/heads/{branch}")
    if code != 0 or not out:
        return ""
    return out.split()[0]


def upstream_remote(repo: str, branch: str) -> str:
    """The remote this branch tracks, or "" — the only remote a bare push may aim at."""
    code, out, _ = git(repo, "config", "--get", f"branch.{branch}.remote")
    return out.strip() if code == 0 else ""


def pick_remote(repo: str, branch: str, explicit: str, cfg: list[str]) -> tuple[str, str]:
    """(remote, note). `note` is non-empty only where we had to fall back."""
    if explicit:
        return explicit, ""
    upstream = upstream_remote(repo, branch)
    if upstream and upstream != ".":
        return upstream, ""
    if not cfg:
        return "", ""
    return cfg[0], f"fallback: {branch} has no upstream; first configured remote is {cfg[0]}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=".", help="repository to inspect")
    ap.add_argument(
        "--remote",
        default="",
        help="remote to push to (default: the branch's upstream, else the first configured)",
    )
    ap.add_argument("--push", action="store_true", help="actually push (default: report only)")
    ap.add_argument("--only", default="", help="comma separated branch names to consider")
    args = ap.parse_args()

    repo = args.repo
    code, out, err = git(repo, "remote")
    if code != 0:
        print(f"not a git repository: {repo} ({err})", file=sys.stderr)
        return 2
    remotes_cfg = [r for r in out.splitlines() if r.strip()]
    if not args.remote and not remotes_cfg:
        print("no remote configured; nothing can be rescued", file=sys.stderr)
        return 2

    only = {b for b in args.only.split(",") if b}
    known = remote_remotes(repo)
    unpushed, protected_hits, diverged, contained = [], [], [], []

    for branch, sha in local_branches(repo):
        if only and branch not in only:
            continue
        on_remote, how, tested = is_on_remote(repo, branch, sha, known)
        if on_remote != "":
            if on_remote == "content":  # only the interesting case is worth a line
                contained.append((branch, sha, how))
            continue
        remote, note = pick_remote(repo, branch, args.remote, remotes_cfg)
        compared = ", ".join(ref.split("refs/remotes/", 1)[-1] for ref in tested) or "no remote ref"
        if branch in PROTECTED:
            protected_hits.append((branch, sha))
            continue
        theirs = remote_sha(repo, remote, branch) if remote else ""
        if theirs:
            diverged.append((branch, sha, theirs, remote))
            continue
        unpushed.append((branch, sha, remote, note, compared))

    for branch, sha, remote, note, compared in unpushed:
        line = f"{branch} {sha[:9]}"
        if not args.push:
            print(f"would push  {line}  → {remote or '?'}  (not equivalent to {compared})" + (f"  [{note}]" if note else ""))
            continue
        code, _, err = git(repo, "push", remote, f"refs/heads/{branch}:refs/heads/{branch}")
        print(
            ("pushed      " if code == 0 else "FAILED      ") + line + f"  → {remote}"
            + (f"  [{note}]" if note else "")
            + ("" if code == 0 else f"  {err}")
        )

    for branch, sha, how in contained:
        print(f"contained   {branch} {sha[:9]}  ({how}; not pushed)")

    for branch, sha in protected_hits:
        print(f"protected   {branch} {sha[:9]}  (local-only; pushing this is a shared-branch decision)")

    for branch, sha, theirs, remote in diverged:
        print(f"diverged    {branch} local {sha[:9]} vs {remote} {theirs[:9]}  (not touched)")

    if not unpushed and not protected_hits and not diverged and not contained:
        print("nothing local-only; every branch tip is on the remote")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
