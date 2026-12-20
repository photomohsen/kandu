"""Prepares a bug report on Kandu for the public repo's Issues tab and, on a yes, files it there (DESIGN §12).

    .venv/bin/python -m kandu.bug_report --title "Dashboard is blank after an update" < body.md
    .venv/bin/python -m kandu.bug_report --title "Dashboard is blank after an update" --yes < body.md

The title and the body (on stdin) are checked against the install's private terms, the same terms the private
guard uses (`kandu/privateterms.py`). The repo is the one `upstream.remote` points to on GitHub. With no private
term found, it prints that repo, its new-issue page, the title and the body; it never calls GitHub and changes
nothing. With `--yes` it files the issue on that repo instead, with no label, and prints its URL. Either way it
refuses, with exit 1 and nothing sent, when a term is found, naming the line that holds it, when the remote is
missing, or when it is not on GitHub. A filing GitHub refuses exits 1 too.
"""
import argparse
import subprocess
import sys

from . import intake
from .config import DEFAULT_LOCAL_DIR, ConfigError, load_config
from .github import GitHub, GitHubError
from .privateterms import all_terms
from .release import remote_repo
from .upstream import INSTALL_DIR

REFUSED = 1


class Refused(Exception):
    pass


def private_lines(title, body, terms):
    """Where each private term is: `title` or `body line N`, with the term. Case-insensitive, as the guard."""
    lowered = [term.lower() for term in terms]
    places = [("title", title), *((f"body line {n}", line) for n, line in enumerate(body.splitlines(), 1))]
    return [f"{where}: {term}" for where, line in places
            for term, low in zip(terms, lowered) if low in line.lower()]


def target_repo(remote, install_dir):
    """`owner/name` of `remote` on GitHub; refuses a missing remote or one not on GitHub. Reads only."""
    done = subprocess.run(["git", "remote", "get-url", remote], cwd=install_dir, capture_output=True, text=True)
    if done.returncode != 0:
        raise Refused(f"there is no git remote named {remote!r} (upstream.remote) in the install")
    repo = remote_repo(remote, install_dir)
    if repo is None:
        raise Refused(f"the remote {remote!r} (upstream.remote) is not on GitHub")
    return repo


def checked(title, body, remote, local_dir, install_dir):
    """The report as it would be filed, `(title, body, terms, repo)`, once it holds no private term and its repo is
    known. Raises Refused, naming each line with a private term."""
    title, body = " ".join(title.split()), body.strip()
    if not title or not body:
        raise Refused("a report needs a title and a body")
    terms = all_terms(local_dir)
    hits = private_lines(title, body, terms)
    if hits:
        raise Refused("private terms found; take them out and run it again:\n" + "\n".join(hits))
    return title, body, terms, target_repo(remote, install_dir)


def report(title, body, terms, repo):
    return "\n".join([
        f"Repo: {repo}",
        f"New issue: https://github.com/{repo}/issues/new",
        "",
        f"Title: {title}",
        "",
        "----- body -----",
        body,
        "----- end of body -----",
        "",
        f"Checked against {len(terms)} private terms: none found. Nothing was sent; the issue is public once filed.",
    ])


def main(argv=None, local_dir=DEFAULT_LOCAL_DIR, install_dir=INSTALL_DIR, out=print, github=None):
    intake.hold_in_review_run("report a bug", "bug_report")
    parser = argparse.ArgumentParser(
        description="Prepare a bug report on Kandu for its public repo; it sends nothing without --yes.")
    parser.add_argument("--title", required=True, help="the issue's title; its body is read from stdin")
    parser.add_argument("--yes", action="store_true",
                        help="file the issue on the public repo; the user has said yes to this exact text")
    args = parser.parse_args(argv)
    try:
        remote = load_config(local_dir).settings.upstream.remote
    except ConfigError as e:
        out(f"refused: config problem: {'; '.join(e.problems)}")
        return REFUSED
    try:
        title, body, terms, repo = checked(args.title, sys.stdin.read(), remote, local_dir, install_dir)
    except Refused as e:
        out(f"refused: {e}")
        return REFUSED
    if not args.yes:
        out(report(title, body, terms, repo))
        return 0
    try:
        url = (github or GitHub()).create_bug_report(repo, title, body)
    except (GitHubError, OSError, subprocess.SubprocessError) as e:
        out(f"not filed on {repo}: {e}")
        return REFUSED
    out(f"Filed on {repo}: {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
