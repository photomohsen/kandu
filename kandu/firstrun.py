"""The first-run setup: the dashboard's page on its first open after `bin/install` (DESIGN §1A).

`bin/install` marks it pending when it writes a fresh config; an install that already had its config never sees it.
While it is pending, every address of the dashboard opens it. Finishing it writes `kandu.yaml` and takes the mark
away, so it never shows again.
"""
import getpass
import os
from pathlib import Path

PENDING = "first-run-setup-pending"  # in the install's config folder, beside kandu.yaml
RECOMMENDED_LIMITS = (70, 50)  # the 5-hour and weekly usage limits, in percent, as bin/install writes them


def pending(local_dir):
    return (Path(local_dir) / PENDING).exists()


def mark_pending(local_dir):
    (Path(local_dir) / PENDING).write_text("Written by bin/install. The dashboard's first-run setup takes it away.\n",
                                            encoding="utf-8")


def mark_done(local_dir):
    (Path(local_dir) / PENDING).unlink(missing_ok=True)


def prerequisites():
    """What `bin/install` finds missing, read again now: one (what, fix) each."""
    from . import install  # here, as install reads the dashboard's token name
    os.environ["PATH"] = install.with_local_bin(os.environ.get("PATH", ""))
    return install.missing_prerequisites(getpass.getuser())


def logins_missing(missing):
    """Of what is missing, what keeps `claude` or `gh` from being logged in."""
    from . import install
    return [what for what, _ in missing if what in install.LOGINS]
