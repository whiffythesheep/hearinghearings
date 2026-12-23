"""Poll Legistar for new hearings, run the pipeline, and open PRs.

For each newly-archived hearing on Calendar.aspx that we haven't
already published or queued, the poller:

1. Filters out stated meetings, vote-only sessions, and anything under
   60 minutes of caption duration (the Viebit VTT's last cue).
2. Creates a fresh ``pending/<event_id>`` branch off master.
3. Runs ``summarize_council_meeting.py --legistar-url ... --no-deploy``.
4. Builds the site, commits, pushes the branch, and opens a PR via
   ``gh``. Cloudflare Pages's branch-preview deployment becomes the
   review surface; merging the PR is the publish step.

With ``--publish`` (how the nightly GitHub Actions run calls it) steps 2
and 4 change: no branch or PR, each hearing is committed straight to
master and pushed, so it goes live with no review.

Idempotency: an event is "handled" iff (a) its Legistar ID appears in
any ``content/*.md``'s ``council_url`` field on master, (b) an open PR
already exists for ``pending/<event_id>``, (c) it is another
committee of an already-handled joint hearing — recognised by a shared
recording fingerprint or a matching date+duration, or, when its own
event has no recording linked, by its committee being named on a hearing
published that day — or (d) its ID is
listed in ``discover_skiplist.txt`` (events deliberately rejected, e.g.
a closed-without-merge PR that should stay dead). Case (c) keeps joint
hearings (one published page, several Legistar IDs) from re-queuing
under their sibling committees' IDs.

CLI:

    python discover_pending.py            # list survivors, process up to --limit
    python discover_pending.py --dry-run  # just report what would happen
    python discover_pending.py --limit 3  # process up to 3 events
    python discover_pending.py --publish  # commit straight to master (nightly)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

from council_scraper import (
    list_calendar_events,
    probe_viebit_captions,
)

REPO_ROOT = Path(__file__).resolve().parent
CONTENT_DIR = REPO_ROOT / "content"
MEETINGS_DIR = REPO_ROOT / "data" / "meetings"
SKIPLIST_PATH = REPO_ROOT / "discover_skiplist.txt"
SITE_BUILD_PY = REPO_ROOT / "site" / "build.py"
SUMMARIZER_PY = REPO_ROOT / "summarize_council_meeting.py"

# Anything matching these patterns in the body name is procedural and
# never gets a summary page. Case-insensitive substring.
# Stated Meetings now go through the full pipeline -- they carry the whole
# Council and real debate. Executive sessions stay skipped: they are closed
# to the public and no recording exists to transcribe.
BODY_SKIP_PATTERNS = ("executive session",)

# Location-cell <em> marker for vote-only sessions on Legistar.
#
# The asterisk is load-bearing: "VOTE*" is a vote-only session, while a
# bare "VOTE" is a meeting that votes on already-heard items AND holds
# new public hearings. Measured 2026-08-19 over one calendar window --
# all 24 "VOTE*" sessions ran 2-25 minutes; the single bare "VOTE"
# (event 1417104, Zoning and Franchises, 2026-08-12) ran 104 minutes and
# opened with "today we are voting on three proposals and holding four
# hearings", three of which were not covered anywhere on the site.
#
# So match "VOTE*" only. A bare "VOTE" falls through to the duration
# probe, which still drops it if it really was a short vote session.
VOTE_ONLY_EM_MARKER = "VOTE*"

MIN_DURATION_SECONDS = 60 * 60  # 1 hour

# The `anthropic` SDK's native `jiter` dependency is intermittently blocked at
# import time by a Windows Application Control (Smart App Control / WDAC)
# policy. The block is transient — a re-run seconds later succeeds — but it
# aborts the pipeline before any work, so the nightly run would otherwise
# silently drop the hearing. Retry only on this signature; genuine pipeline
# failures must not be retried (a full re-run is expensive).
IMPORT_FAILURE_SIGNATURES = (
    "DLL load failed while importing",
    "Application Control policy has blocked",
)
PIPELINE_IMPORT_RETRIES = 2  # extra attempts after the first (3 total)

# Pipeline failures that mean "the Council has not finished posting this
# hearing yet", not "something is broken": the hearing is retried on the
# next run and reported as waiting, without failing the run.
WAITING_SIGNATURES = {
    "No caption URL found on Viebit watch page": "recording has no captions yet",
    "No video archived yet": "no recording yet",
    "may not have auto-generated captions yet": "recording has no captions yet",
}

# The GitHub issue that lists hearings held on an earlier day and still not
# published. Opening it, and each comment naming a newly stuck hearing,
# notifies the repo owner; edits to the list do not.
WAITING_ISSUE_TITLE = "Hearings waiting to be published"
WAITING_ISSUE_LABEL = "hearings-waiting"
PIPELINE_RETRY_DELAY_SECONDS = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("discover_pending")


# --- preconditions ------------------------------------------------------


def check_preconditions(dry_run: bool) -> None:
    """Bail early on missing tools, dirty tree, or wrong branch."""
    if not SUMMARIZER_PY.exists() or not SITE_BUILD_PY.exists():
        sys.exit("discover_pending.py must be run from the repo root.")
    if subprocess.run(
        ["gh", "--version"], capture_output=True, text=True,
    ).returncode != 0:
        sys.exit("`gh` CLI not found. Install from https://cli.github.com/.")
    auth = subprocess.run(
        ["gh", "auth", "status"], capture_output=True, text=True,
    )
    if auth.returncode != 0:
        sys.exit(f"gh not authenticated:\n{auth.stderr}")
    if dry_run:
        return
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout.strip()
    if branch != "master":
        sys.exit(f"Expected master, currently on {branch}. Switch back first.")
    dirty = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout.strip()
    if dirty:
        sys.exit(
            "Working tree is dirty — commit or stash before running the "
            "poller so pending branches start from a clean base."
        )


def sync_master() -> None:
    """Fast-forward local master to ``origin/master`` before scanning.

    PRs are merged remotely on GitHub, which never touches this local
    repo. The idempotency sets (``published_event_ids``,
    ``published_signatures``) glob the local ``content/`` directory, so a
    stale master makes every hearing merged via GitHub since the last
    local pull invisible to dedup — it gets re-queued as a duplicate. It
    also leaves pending branches cut from a stale base, which then
    conflict on merge. The working tree is already verified clean by
    ``check_preconditions``, so a hard reset to ``origin/master`` is safe.
    """
    fetch = git("fetch", "origin", "master", check=False)
    if fetch.returncode != 0:
        logger.warning("git fetch failed, scanning local master as-is: %s",
                       fetch.stderr.strip())
        return
    before = git("rev-parse", "HEAD").stdout.strip()
    git("reset", "--hard", "origin/master")
    after = git("rev-parse", "HEAD").stdout.strip()
    if before != after:
        logger.info("Synced master to origin: %s -> %s",
                    before[:9], after[:9])


# --- idempotency sources ------------------------------------------------


_PUBLISHED_ID_RE = re.compile(
    r"^council_url:.*[?&]ID=(\d+)", re.MULTILINE | re.IGNORECASE,
)


def skiplisted_event_ids() -> set[str]:
    """Event IDs deliberately rejected, from ``discover_skiplist.txt``.

    One Legistar event ID per line; ``#`` starts a comment. Used for
    hearings we decided not to publish (e.g. a pending PR closed
    without merging), so the poller never re-queues them.
    """
    ids: set[str] = set()
    if not SKIPLIST_PATH.is_file():
        return ids
    for line in SKIPLIST_PATH.read_text(encoding="utf-8").splitlines():
        entry = line.split("#", 1)[0].strip()
        if entry.isdigit():
            ids.add(entry)
    return ids


def deferred_event_ids() -> set[str]:
    """Event IDs the record layer knows were deferred (never held).

    Legistar leaves a deferred meeting on the calendar with an agenda and no
    video, so without this every deferral looks like a missing recording.
    ``data/meetings/`` is refreshed nightly by ``refresh_record_nightly.py``.
    """
    ids: set[str] = set()
    for path in MEETINGS_DIR.glob("*.json"):
        try:
            meeting = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if meeting.get("agenda_status") == "Deferred":
            ids.add(path.stem)
    return ids


def published_event_ids() -> set[str]:
    """Scan content/*.md front matter for already-published event IDs."""
    ids: set[str] = set()
    if not CONTENT_DIR.is_dir():
        return ids
    for md in CONTENT_DIR.glob("*.md"):
        try:
            text = md.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in _PUBLISHED_ID_RE.finditer(text):
            ids.add(m.group(1))
    return ids


def _video_fingerprint(url: str | None) -> str | None:
    """Shape-tolerant identity for a Viebit recording.

    A joint hearing's committee events are separate Legistar records
    (distinct IDs) that all link the same recording. The watch URL
    surfaces in two shapes — ``/watch?hash=<hash>`` and
    ``/vod/?...v=<file>.mp4`` — so we key on whichever is present. The
    two shapes are not interconvertible without a network lookup, so a
    hearing published under one shape won't match a calendar row in the
    other; ``published_signatures`` also returns a date+duration set as
    the backstop for that case.
    """
    if not url:
        return None
    m = re.search(r"[?&]hash=([A-Za-z0-9]+)", url)
    if m:
        return f"hash:{m.group(1)}"
    m = re.search(r"[?&]v=([^&]+?\.mp4)", url)
    if m:
        return f"file:{m.group(1)}"
    return None


def _duration_to_minutes(text: str) -> int | None:
    """Parse a stored ``duration`` like ``"5hrs 56m"`` into whole minutes."""
    if not text:
        return None
    h = re.search(r"(\d+)\s*hr", text)
    m = re.search(r"(\d+)\s*m(?:in)?\b", text)
    if not h and not m:
        return None
    return (int(h.group(1)) if h else 0) * 60 + (int(m.group(1)) if m else 0)


def published_signatures() -> tuple[set[str], set[tuple[str, int]]]:
    """Recording fingerprints and (date, duration-minute) pairs already published.

    Complements ``published_event_ids``: a joint hearing is published
    under one committee's Legistar ID, so its *sibling* committees keep
    re-appearing on the calendar under their own IDs. They share the
    recording, so they share a video fingerprint and a date+duration.
    """
    fps: set[str] = set()
    date_durs: set[tuple[str, int]] = set()
    if not CONTENT_DIR.is_dir():
        return fps, date_durs
    for md in CONTENT_DIR.glob("*.md"):
        try:
            fm = parse_front_matter(md)
        except OSError:
            continue
        fp = _video_fingerprint(fm.get("viebit_url", ""))
        if fp:
            fps.add(fp)
        d = fm.get("date", "")
        mins = _duration_to_minutes(fm.get("duration", ""))
        if d and mins is not None:
            date_durs.add((d, mins))
    return fps, date_durs


def _committee_key(name: str) -> str:
    """Fold a committee name for matching (same rule as the summarizer's
    ``normalize_committee_name``: "&" and "and" agree, case and punctuation
    are ignored)."""
    key = name.lower().replace("&", " and ")
    key = re.sub(r"[^a-z0-9 ]+", " ", key)
    return re.sub(r"\s+", " ", key).strip()


def published_committees_by_date() -> dict[str, set[str]]:
    """``{date: {committee key, ...}}`` over every published hearing.

    A joint hearing is one recording, but Legistar keeps one event per
    committee and often links the video on only one of them. The others
    show "no recording" forever, so without this they would sit on the
    waiting list (and in the waiting issue) after the hearing is live.
    The published page's pipe-delimited ``committee`` field names every
    committee it covers.
    """
    by_date: dict[str, set[str]] = {}
    if not CONTENT_DIR.is_dir():
        return by_date
    for md in CONTENT_DIR.glob("*.md"):
        try:
            fm = parse_front_matter(md)
        except OSError:
            continue
        d = fm.get("date", "")
        if not d:
            continue
        by_date.setdefault(d, set()).update(
            _committee_key(c) for c in fm.get("committee", "").split("|") if c.strip())
    return by_date


_PENDING_BRANCH_RE = re.compile(r"^pending/(\d+)\b")


def open_pr_event_ids() -> set[str]:
    """Event IDs that already have an open ``pending/*`` PR on GitHub."""
    res = subprocess.run(
        # No --search: GitHub's search index can silently return nothing
        # (it did while the account was flagged). List and filter instead.
        ["gh", "pr", "list", "--state", "open", "--limit", "200",
         "--json", "headRefName"],
        cwd=REPO_ROOT, capture_output=True, text=True,
    )
    if res.returncode != 0:
        logger.warning("gh pr list failed: %s", res.stderr.strip())
        return set()
    ids: set[str] = set()
    for pr in json.loads(res.stdout or "[]"):
        m = _PENDING_BRANCH_RE.match(pr.get("headRefName", ""))
        if m:
            ids.add(m.group(1))
    return ids


def local_pending_branch_event_ids() -> set[str]:
    """Event IDs with a local ``pending/*`` branch (from a previous failed run)."""
    res = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:short)",
         "refs/heads/pending/"],
        cwd=REPO_ROOT, capture_output=True, text=True,
    )
    if res.returncode != 0:
        return set()
    ids: set[str] = set()
    for line in res.stdout.splitlines():
        m = _PENDING_BRANCH_RE.match(line.strip())
        if m:
            ids.add(m.group(1))
    return ids


# --- filtering ----------------------------------------------------------


def should_skip(event: dict) -> str | None:
    """Return a one-word skip reason, or None if the event should proceed.

    Order matters for the tally, not for the outcome. Date, body and VOTE
    marker are all tested *before* agenda/video presence so that the
    missing-recording labels describe only events that would otherwise have
    been published. Testing presence first lumped future meetings (no
    recording yet, legitimately) and vote-only sessions in with genuine
    gaps, inflating one opaque bucket roughly twofold and making it
    impossible to tell from the log which half was missing. That ambiguity
    kept a non-existent "Viebit detection miss" open across three sessions;
    checked against Viebit's catalogue on 2026-09-13, real misses over a
    three-month window numbered zero.

    Every branch still returns a skip, so which events proceed is unchanged.
    """
    if not event["event_date"]:
        return "no-date"
    try:
        d = datetime.strptime(event["event_date"], "%Y-%m-%d").date()
    except ValueError:
        return "bad-date"
    if d > date.today():
        return "future"
    body_lower = event["body_name"].lower()
    if any(p in body_lower for p in BODY_SKIP_PATTERNS):
        return "stated/executive"
    if event["location_em"].strip().upper().startswith(VOTE_ONLY_EM_MARKER):
        return "vote-only"
    if not event["has_agenda"] and not event["has_video"]:
        return "no-agenda-or-video"
    if not event["has_agenda"]:
        return "no-agenda"
    if not event["has_video"]:
        return "no-video"
    return None


# --- pipeline drive -----------------------------------------------------


def _run_pipeline_once(cmd: list[str]) -> tuple[int, str]:
    """Run the pipeline once, streaming combined output live while capturing it.

    Pipes ``y\\n`` to stdin so the optional agenda/video mismatch prompt
    auto-accepts — the YouTube resolver already gates on a Jaccard
    score and only the rare false positive trips that prompt.

    The summarizer logs progress to stderr, so we merge stderr into stdout
    and tee each line to our own stderr (preserving live progress in
    discover.log) while buffering it for import-failure signature matching.
    Returns ``(returncode, combined_output)``.
    """
    proc = subprocess.Popen(
        cmd, cwd=REPO_ROOT, text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    # Pre-answer the single-line mismatch prompt (if any) and close stdin.
    try:
        assert proc.stdin is not None
        proc.stdin.write("y\n")
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        pass
    captured: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stderr.write(line)
        captured.append(line)
    proc.wait()
    return proc.returncode, "".join(captured)


def _is_import_failure(output: str) -> bool:
    """True when the pipeline aborted on the transient jiter/AppControl block."""
    return any(sig in output for sig in IMPORT_FAILURE_SIGNATURES)


def waiting_reason(output: str) -> str | None:
    """Why a failed pipeline run is only waiting on the Council, if it is."""
    return next((why for sig, why in WAITING_SIGNATURES.items() if sig in output), None)


def run_pipeline(legistar_url: str) -> tuple[bool, str]:
    """Invoke summarize_council_meeting.py for one event.

    Retries only when the run aborts on the transient jiter/AppControl DLL
    block at import time (see IMPORT_FAILURE_SIGNATURES); any other nonzero
    exit is a real failure and returned immediately. Returns ``(ok, output)``.
    """
    cmd = [
        sys.executable, str(SUMMARIZER_PY),
        "--legistar-url", legistar_url,
        "--no-deploy",
    ]
    logger.info("Running pipeline: %s", " ".join(cmd[1:]))
    attempts = 1 + PIPELINE_IMPORT_RETRIES
    for attempt in range(1, attempts + 1):
        rc, output = _run_pipeline_once(cmd)
        if rc == 0:
            return True, output
        if _is_import_failure(output) and attempt < attempts:
            logger.warning(
                "Pipeline aborted at import on attempt %d/%d (transient "
                "jiter/AppControl DLL block); retrying in %ds.",
                attempt, attempts, PIPELINE_RETRY_DELAY_SECONDS,
            )
            time.sleep(PIPELINE_RETRY_DELAY_SECONDS)
            continue
        if _is_import_failure(output):
            logger.error(
                "Pipeline STILL failing at import after %d attempts "
                "(jiter/AppControl DLL block). Hearing dropped — a manual "
                "re-run usually succeeds. Consider allowlisting the jiter "
                ".pyd in the Application Control policy.",
                attempts,
            )
        else:
            logger.error("Pipeline exited with code %s", rc)
        return False, output
    return False, ""


def build_site() -> bool:
    res = subprocess.run(
        [sys.executable, str(SITE_BUILD_PY.name)],
        cwd=SITE_BUILD_PY.parent,
    )
    return res.returncode == 0


def new_markdown_files() -> list[Path]:
    """Untracked or modified content/*.md files since master."""
    res = subprocess.run(
        ["git", "status", "--porcelain", "-z", "content/"],
        cwd=REPO_ROOT, capture_output=True, check=True,
    )
    # -z is NUL-separated and never quotes, so a non-ASCII slug
    # ("pied-a-terre" with the accent) arrives intact. Plain --porcelain
    # octal-escapes it to "pied-\303\240-terre" and the path stops
    # resolving. Decode explicitly: text=True would use the Windows
    # locale codepage, not UTF-8.
    paths: list[Path] = []
    skip_next = False
    for field in res.stdout.decode("utf-8").split("\0"):
        if skip_next:
            skip_next = False
            continue
        # Porcelain v1: two status chars, space, path.
        if len(field) < 4:
            continue
        # A rename emits the old path as a bare trailing field.
        skip_next = field[0] == "R"
        path = field[3:]
        if path.endswith(".md"):
            paths.append(REPO_ROOT / path)
    return paths


# --- PR body ------------------------------------------------------------


def parse_front_matter(md_path: Path) -> dict:
    text = md_path.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.DOTALL)
    if not m:
        return {"_body": text}
    fm: dict = {"_body": m.group(2)}
    for line in m.group(1).splitlines():
        kv = re.match(r'(\w+):\s*"?(.*?)"?\s*$', line)
        if kv:
            fm[kv.group(1)] = kv.group(2)
    return fm


def summary_preview(body_md: str, max_chars: int = 600) -> str:
    """First ~600 chars of the rendered summary, lightly cleaned for phone reading."""
    # Skip the "Summary" h2 and any leading blank lines.
    text = re.sub(r"^#+\s.*?\n", "", body_md, count=1).strip()
    if len(text) > max_chars:
        cut = text.rfind(" ", 0, max_chars)
        if cut > max_chars - 80:
            text = text[:cut] + " …"
        else:
            text = text[:max_chars] + " …"
    return text


def compose_pr_body(md_path: Path, event: dict) -> str:
    fm = parse_front_matter(md_path)
    committee = fm.get("committee", "?")
    title = fm.get("title", "?")
    duration = fm.get("duration", "?")
    youtube_url = fm.get("youtube_url", "")
    viebit_url = fm.get("viebit_url", "")
    council_url = fm.get("council_url", event["council_url"])
    video_link = youtube_url or viebit_url or "(none)"

    lines = [
        f"**{committee}** — {fm.get('date', event['event_date'])} · {duration}",
        f"_{title}_",
        "",
        f"- Video: {video_link}",
        f"- Council: {council_url}",
        "",
        "## Summary preview",
        "",
        summary_preview(fm.get("_body", "")),
        "",
        "---",
        "_Merge to publish. Cloudflare's preview deployment for this "
        "branch is the live review surface — open the link in the "
        "Cloudflare PR comment below._",
    ]
    return "\n".join(lines)


# --- branch + PR machinery ---------------------------------------------


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True,
        check=check,
    )


def delete_branch_if_empty(branch: str) -> None:
    """Delete ``branch`` when the run left it identical to master.

    A pipeline that fails before its first commit leaves an empty
    ``pending/<id>`` branch. Left in place, every later run counts it as
    ``local-pending`` and skips the event -- suppressing it permanently and
    silently. A branch carrying real commits, or a dirty tree, is left alone
    for manual inspection as before.
    """
    dirty = git("status", "--porcelain", check=False)
    if dirty.returncode != 0 or dirty.stdout.strip():
        logger.warning(
            "Working tree not clean after %s; leaving the branch in place "
            "for inspection.", branch,
        )
        return
    ahead = git("rev-list", "--count", f"master..{branch}", check=False)
    if ahead.returncode != 0 or ahead.stdout.strip() != "0":
        return
    if git("branch", "-D", branch, check=False).returncode == 0:
        logger.info(
            "Deleted empty branch %s so the event is retried, not "
            "suppressed.", branch,
        )


def publish_event(event: dict) -> str:
    """Run the pipeline and commit the hearing straight to master.

    The nightly GitHub Actions run uses this instead of a PR. A failure
    discards whatever the pipeline wrote, so the next event starts clean.
    """
    logger.info("=== %s | %s | %s",
                event["event_id"], event["event_date"], event["body_name"])
    ok, output = run_pipeline(event["council_url"])
    new_md = new_markdown_files() if ok else []
    why = None if ok else waiting_reason(output)
    status = (f"waiting: {why}" if why else
              "pipeline-failed" if not ok else
              "no-output" if not new_md else
              "site-build-failed" if not build_site() else "")
    if status:
        if ok and not new_md:
            logger.error("Pipeline succeeded but no new content/*.md found")
        git("checkout", "--", ".", check=False)
        git("clean", "-fd", "--", "content", "site/output", check=False)
        return status

    fm = parse_front_matter(new_md[0])
    git("add", "-A")
    commit = git("commit", "-m",
                 f"Publish: {fm.get('committee', '?')}, {fm.get('title', '?')}",
                 check=False)
    if commit.returncode != 0:
        logger.error("git commit failed: %s", commit.stderr)
        return "commit-failed"
    push = git("push", "origin", "master", check=False)
    if push.returncode != 0:
        logger.error("git push failed: %s", push.stderr)
        return "push-failed"
    logger.info("Published %s", new_md[0].name)
    return "ok"


def process_event(event: dict) -> str:
    """Run pipeline + open PR for one event. Returns status string."""
    branch = f"pending/{event['event_id']}"
    logger.info("=== %s | %s | %s",
                event["event_id"], event["event_date"], event["body_name"])

    git("checkout", "-b", branch)
    try:
        ok, output = run_pipeline(event["council_url"])
        if not ok:
            why = waiting_reason(output)
            return f"waiting: {why}" if why else "pipeline-failed"
        new_md = new_markdown_files()
        if not new_md:
            logger.error("Pipeline succeeded but no new content/*.md found")
            return "no-output"
        md_path = new_md[0]
        if not build_site():
            return "site-build-failed"

        fm = parse_front_matter(md_path)
        commit_title = (
            f"Publish: {fm.get('committee', '?')}, {fm.get('title', '?')}"
        )

        git("add", "-A")
        commit = git("commit", "-m", commit_title, check=False)
        if commit.returncode != 0 and "nothing to commit" not in commit.stdout:
            logger.error("git commit failed: %s", commit.stderr)
            return "commit-failed"

        push = git("push", "-u", "origin", branch, check=False)
        if push.returncode != 0:
            logger.error("git push failed: %s", push.stderr)
            return "push-failed"

        pr_body = compose_pr_body(md_path, event)
        pr = subprocess.run(
            ["gh", "pr", "create",
             "--base", "master",
             "--head", branch,
             "--title", commit_title,
             "--body", pr_body],
            cwd=REPO_ROOT, capture_output=True, text=True,
        )
        if pr.returncode != 0:
            logger.error("gh pr create failed: %s", pr.stderr)
            return "pr-failed"
        logger.info("PR opened: %s", pr.stdout.strip())
        return "ok"
    finally:
        # Return to master no matter what so the next event starts clean.
        # If the branch has uncommitted work (we failed before commit),
        # leave it alone — user inspects manually.
        co = git("checkout", "master", check=False)
        if co.returncode != 0:
            logger.warning(
                "Could not return to master cleanly (branch %s left in "
                "place for inspection): %s", branch, co.stderr.strip(),
            )
        else:
            delete_branch_if_empty(branch)


# --- reporting ----------------------------------------------------------


def _event_line(e: dict, note: str) -> str:
    return (f"| {e['event_date']} | [{e['body_name']}]({e['council_url']}) "
            f"| {note} | {e['event_id']} |")


def report(waiting: list[tuple[dict, str]],
           errors: list[tuple[dict, str]], publish: bool) -> None:
    """Say what could not be published, where the owner will see it.

    Every run logs it and writes it to the GitHub job summary. A hearing held
    on an earlier day that is still waiting is "overdue": with ``--publish``
    on GitHub Actions the overdue list is kept in one issue (see
    ``update_waiting_issue``). Hearings held today are not overdue; their
    recordings and captions usually appear within hours.
    """
    today = date.today().isoformat()
    overdue = sorted(((e, why) for e, why in waiting if e["event_date"] < today),
                     key=lambda x: (x[0]["event_date"], x[0]["event_id"]))
    for e, why in waiting:
        logger.info("  waiting %s | %s | %s — %s", e["event_id"],
                    e["event_date"], e["body_name"][:50], why)
    head = "| Held | Meeting | Why | Event |\n|---|---|---|---|"
    parts = []
    if errors:
        parts.append("### Failed\n\n" + head + "\n" + "\n".join(
            _event_line(e, st) for e, st in errors))
    if overdue:
        parts.append("### Waiting on the Council\n\n" + head + "\n" + "\n".join(
            _event_line(e, why) for e, why in overdue))
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("## New hearings\n\n" + ("\n\n".join(parts) or
                    "Nothing failed and nothing is overdue.") + "\n")
    if publish and os.environ.get("GITHUB_ACTIONS") == "true":
        try:
            update_waiting_issue(overdue)
        except Exception as ex:  # reporting must never break publishing
            logger.warning("Could not update the waiting-hearings issue: %s", ex)


_ISSUE_IDS_RE = re.compile(r"<!-- waiting: ([\d,]*) -->")


def _gh(*args: str) -> str:
    res = subprocess.run(["gh", *args], cwd=REPO_ROOT,
                         capture_output=True, text=True, check=True)
    return res.stdout


def update_waiting_issue(overdue: list[tuple[dict, str]]) -> None:
    """Keep one GitHub issue listing overdue hearings.

    The issue is opened when a hearing first becomes overdue (GitHub notifies
    the repo owner), and a comment names each newly overdue hearing after
    that (another notification). Re-runs only edit the list, which notifies
    no one, so a hearing stuck for a week sends one email, not one per run.
    When nothing is overdue the issue is closed. To stop waiting for a
    hearing that will never be published, add its event ID to
    ``discover_skiplist.txt``.
    """
    found = json.loads(_gh("issue", "list", "--state", "all", "--label",
                           WAITING_ISSUE_LABEL, "--limit", "1",
                           "--json", "number,state,body"))
    issue = found[0] if found else None
    ids = [e["event_id"] for e, _ in overdue]
    before: set[str] = set()
    if issue and issue["state"] == "OPEN":
        m = _ISSUE_IDS_RE.search(issue.get("body") or "")
        before = set(filter(None, m.group(1).split(","))) if m else set()
    if not overdue:
        if issue and issue["state"] == "OPEN":
            _gh("issue", "close", str(issue["number"]), "--comment",
                "Nothing is waiting any more: every held hearing is published.")
        return
    body = (
        "Hearings held on an earlier day that the nightly run could not "
        "publish yet, usually because the Council has not linked or "
        "captioned the recording. They are retried on every run and drop "
        "off this list once published; the issue closes itself when the "
        "list is empty. To give up on one, add its event ID to "
        "`discover_skiplist.txt`.\n\n"
        "| Held | Meeting | Why | Event |\n|---|---|---|---|\n"
        + "\n".join(_event_line(e, why) for e, why in overdue)
        + f"\n\n_Updated {datetime.now():%Y-%m-%d %H:%M} New York time._"
        + f"\n<!-- waiting: {','.join(ids)} -->\n"
    )
    new = [(e, why) for e, why in overdue if e["event_id"] not in before]
    if issue is None:
        _gh("label", "create", WAITING_ISSUE_LABEL, "--force",
            "--color", "c5def5", "--description", "Hearings the nightly run is waiting on")
        _gh("issue", "create", "--title", WAITING_ISSUE_TITLE,
            "--label", WAITING_ISSUE_LABEL, "--body", body)
        return
    number = str(issue["number"])
    if issue["state"] != "OPEN":
        _gh("issue", "reopen", number)
    _gh("issue", "edit", number, "--body", body)
    if new and before:
        _gh("issue", "comment", number, "--body",
            "Newly waiting:\n\n" + "\n".join(
                f"- {e['event_date']} {e['body_name']} ({why})" for e, why in new))
    elif new and issue["state"] != "OPEN":
        _gh("issue", "comment", number, "--body",
            "Waiting again:\n\n" + "\n".join(
                f"- {e['event_date']} {e['body_name']} ({why})" for e, why in new))


# --- main ---------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--dry-run", action="store_true",
        help="List candidates and skip reasons; make no git/network changes "
             "beyond reading the calendar and duration probes.",
    )
    p.add_argument(
        "--limit", type=int, default=3,
        help="Maximum events to process this run (default: 3). Each event "
             "costs ~$0.30 and takes ~5–10 minutes.",
    )
    p.add_argument(
        "--publish", action="store_true",
        help="Commit each hearing straight to master and push (no branch, "
             "no PR, no review). Used by the nightly GitHub Actions run.",
    )
    p.add_argument(
        "--no-duration-check", action="store_true",
        help="Skip the Viebit duration probe (saves ~5s per candidate). "
             "Use only when the title/VOTE filters are known to be enough.",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()
    check_preconditions(args.dry_run)
    if not args.dry_run:
        sync_master()

    events = list_calendar_events()
    skiplisted = skiplisted_event_ids()
    published = published_event_ids()
    pub_fps, pub_date_durs = published_signatures()
    pub_committees = published_committees_by_date()
    pr_open = open_pr_event_ids()
    local_pending = local_pending_branch_event_ids()

    # Recording fingerprint per calendar row, for joint-hearing sibling
    # dedup: events already queued (open PR / local branch), skiplisted,
    # or surviving earlier in this same run that share a recording must
    # collapse to one, since each carries a distinct Legistar ID.
    fp_by_id = {e["event_id"]: _video_fingerprint(e["video_url"]) for e in events}
    pending_fps = {fp_by_id.get(i) for i in (pr_open | local_pending | skiplisted)}
    pending_fps.discard(None)

    logger.info(
        "Calendar=%d | published=%d | open PRs=%d | local pending branches=%d",
        len(events), len(published), len(pr_open), len(local_pending),
    )

    deferred = deferred_event_ids()
    candidates: list[dict] = []
    skipped: dict[str, int] = {}
    seen_fps: set[str] = set()
    # Held hearings we would publish but cannot yet: (event, why).
    waiting: list[tuple[dict, str]] = []
    for e in events:
        if e["event_id"] in skiplisted:
            skipped["skiplisted"] = skipped.get("skiplisted", 0) + 1
            continue
        if e["event_id"] in published:
            skipped["already-published"] = skipped.get("already-published", 0) + 1
            continue
        if e["event_id"] in pr_open:
            skipped["pr-open"] = skipped.get("pr-open", 0) + 1
            continue
        if e["event_id"] in local_pending:
            skipped["local-pending"] = skipped.get("local-pending", 0) + 1
            continue
        reason = should_skip(e)
        if reason in ("no-video", "no-agenda", "no-agenda-or-video") and e["event_id"] in deferred:
            reason = "deferred"
        if reason == "no-video" and _committee_key(e["body_name"]) in pub_committees.get(
                e["event_date"], ()):
            # A joint hearing's other committee: the recording is linked on
            # the sibling event and the hearing is already published.
            reason = "sibling-published-joint"
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
            if reason in ("no-video", "no-agenda", "no-agenda-or-video"):
                waiting.append((e, {"no-video": "no recording linked on Legistar yet",
                                    "no-agenda": "no agenda on Legistar yet"}.get(
                                        reason, "no recording or agenda on Legistar yet")))
            continue
        fp = fp_by_id.get(e["event_id"])
        if fp and fp in pub_fps:
            skipped["sibling-published"] = skipped.get("sibling-published", 0) + 1
            continue
        if fp and fp in pending_fps:
            skipped["sibling-queued"] = skipped.get("sibling-queued", 0) + 1
            continue
        if fp and fp in seen_fps:
            skipped["sibling-same-run"] = skipped.get("sibling-same-run", 0) + 1
            continue
        if fp:
            seen_fps.add(fp)
        candidates.append(e)

    # Duration check (slow-ish; do after cheap filters).
    survivors: list[dict] = []
    if args.no_duration_check:
        survivors = candidates
    else:
        for e in candidates:
            status, secs = probe_viebit_captions(e["video_url"])
            if status == "no-captions":
                # The recording is up but not captioned: the pipeline would
                # fail on it. Hold it back so it neither takes one of this
                # run's --limit slots nor costs a Claude call, and report it.
                skipped["no-captions"] = skipped.get("no-captions", 0) + 1
                waiting.append((e, "recording has no captions yet"))
                continue
            if status == "partial-captions" and (secs or 0) >= MIN_DURATION_SECONDS:
                # Text for only part of the recording. Publishing now would
                # freeze a fragment as the finished page, so wait for the rest.
                skipped["partial-captions"] = skipped.get("partial-captions", 0) + 1
                waiting.append((e, "captions cover only part of the recording"))
                continue
            if secs is None:
                # Unknown duration — let it through; the pipeline itself
                # will surface any caption-source issues.
                survivors.append(e)
                continue
            if secs < MIN_DURATION_SECONDS:
                skipped["under-1h"] = skipped.get("under-1h", 0) + 1
                logger.info(
                    "  drop %s (%s) — duration %d:%02d under threshold",
                    e["event_id"], e["body_name"][:40],
                    secs // 60, secs % 60,
                )
                continue
            mins = round(secs / 60)
            if any((e["event_date"], mins + d) in pub_date_durs
                   for d in (-1, 0, 1)):
                skipped["sibling-published-dur"] = (
                    skipped.get("sibling-published-dur", 0) + 1
                )
                logger.info(
                    "  drop %s (%s) — date+duration matches a published "
                    "hearing (joint-hearing sibling)",
                    e["event_id"], e["body_name"][:40],
                )
                continue
            e["_duration_s"] = secs
            survivors.append(e)

    logger.info("Skipped tally: %s", skipped)
    logger.info("Survivors: %d", len(survivors))
    for e in survivors:
        dur = e.get("_duration_s")
        dur_s = f" ({dur // 60}m)" if dur else ""
        logger.info(
            "  %s | %s | %s%s",
            e["event_id"], e["event_date"], e["body_name"][:50], dur_s,
        )

    if args.dry_run:
        report(waiting, [], publish=False)
        logger.info("Dry run — no branches or PRs created.")
        return

    processed = 0
    statuses: list[tuple[str, str]] = []
    for e in survivors:
        if processed >= args.limit:
            logger.info(
                "Hit --limit %d. %d candidates remain for a later run.",
                args.limit, len(survivors) - processed,
            )
            break
        status = publish_event(e) if args.publish else process_event(e)
        statuses.append((e["event_id"], status))
        processed += 1
        if status.startswith("waiting: "):
            waiting.append((e, status.removeprefix("waiting: ")))

    logger.info("Done. Outcomes: %s", statuses)
    by_id = {e["event_id"]: e for e in survivors}
    errors = [(by_id[i], st) for i, st in statuses
              if st != "ok" and not st.startswith("waiting: ")]
    report(waiting, errors, publish=args.publish)
    if errors:
        # A real failure (not the Council still posting a hearing): fail the
        # run so GitHub emails the owner instead of reporting success.
        sys.exit(f"{len(errors)} hearing(s) failed: "
                 + ", ".join(f"{e['event_id']} ({st})" for e, st in errors))


if __name__ == "__main__":
    main()
