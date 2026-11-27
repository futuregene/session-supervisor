"""Unique temporary names for the atomic "write, then replace" pattern.

Every writer in this tree used ``<path>.tmp`` as its temporary filename, so two
processes writing the same file shared one temporary name. Measured 2026-11-27
(CI on PR #536): scan, the wake turn and taskruns writing ``state/taskruns.json``
at once made one of them exit 1 with ``FileNotFoundError`` on
``os.replace`` — the first rename had already consumed the shared temporary.

A lost rename is worse than a retry: it is a lost state update, and for the
inbox it would be a lost event. ``unique_tmp()`` returns a name only this call
uses; it still sits in the target's directory, so ``os.replace`` stays atomic
and never crosses a filesystem boundary.
"""
import os
import tempfile


def unique_tmp(path):
    """A fresh, already-created temporary path beside ``path``."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory,
                               prefix=os.path.basename(path) + ".",
                               suffix=".tmp")
    os.close(fd)
    # `mkstemp` creates 0600; these files used to come out 0644 via the umask and
    # the desktop app and other tools read them, so keep the old mode.
    os.chmod(tmp, 0o644)
    return tmp
