"""Scrape the NYC Council Legistar website (Calendar + MeetingDetail).

The public website (council.nyc.gov / legistar.council.nyc.gov) exposes
agenda PDFs, video links, and canonical meeting URLs without
authentication. This module wraps that scraping so the summarizer can
auto-fill the manual inputs from a single Legistar URL.

Entry points:

    scrape_event(legistar_url, *, agenda_cache_dir) -> dict
        Per-event MeetingDetail scrape (used by the summarizer's
        --legistar-url flow).

    list_calendar_events() -> list[dict]
        Trigger source for the discovery poller — parses the ~100
        most-recent rows of Calendar.aspx, including body name, date,
        agenda/video availability, the location-row VOTE marker, and
        (when available) the decoded Viebit URL straight from the row's
        onclick handler.

    fetch_viebit_duration_seconds(viebit_url) -> int | None
    probe_viebit_captions(viebit_url) -> (status, seconds)
        Reads the final caption cue's end timestamp from a Viebit watch
        page without parsing the whole VTT. Used by the discovery
        filter to drop short procedural hearings before the expensive
        pipeline run.
"""

from __future__ import annotations

import base64
import html as html_lib
import logging
import re
import urllib.parse as up
from collections import deque
from datetime import datetime
from io import StringIO
from pathlib import Path

import requests
import webvtt
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

LEGISTAR_HOST = "https://legistar.council.nyc.gov"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*",
}

logger = logging.getLogger(__name__)


def http_session() -> requests.Session:
    """A session that retries brief failures (dropped connections, TLS
    errors, 429 and 5xx) for about a minute before giving up.

    Legistar drops connections in bursts; without this one dropped request
    fails a whole run. Other statuses (404, 410) are returned as they are.
    """
    retry = Retry(total=5, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=("GET", "HEAD"), raise_on_status=False)
    session = requests.Session()
    session.headers.update(BROWSER_HEADERS)
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


HTTP = http_session()


def parse_legistar_url(url: str) -> tuple[str, str]:
    """Extract (event_id, event_guid) from a MeetingDetail URL."""
    m = re.search(
        r"MeetingDetail\.aspx\?ID=(\d+)&[^\"\s]*GUID=([A-F0-9-]+)",
        url,
        re.IGNORECASE,
    )
    if not m:
        raise ValueError(f"Not a Legistar MeetingDetail URL: {url}")
    return m.group(1), m.group(2)


def _decode_video_url(html: str) -> str | None:
    """Decode the base64 video URL out of the page's onclick handler.

    The handler is rendered as `OpenTelerikWindow(&#39;Video.aspx?Mode=Auto&amp;URL=<base64>&#39;,...)`,
    with HTML-escaped quotes and ampersands. A loose match between
    `URL=` and the next non-base64 character is reliable here because
    the only consumer of this string is the player popup.
    """
    m = re.search(r"OpenTelerikWindow\(.+?URL=([A-Za-z0-9%+/=]+)", html)
    if not m:
        return None
    encoded = up.unquote(m.group(1))
    try:
        return base64.b64decode(encoded).decode("ascii")
    except Exception as e:
        logger.warning("Failed to base64-decode video URL: %s", e)
        return None


def labelled_field(page_html, label):
    """Pull a `Label: <span>value</span>` field off a Legistar detail page.

    Try the span wrapper before the anchor one. Several values nest a link
    inside the span ("Linda Lee" inside Sponsors, which also carries
    "(by request of the Mayor)"), and matching the anchor first closes the
    capture early and silently truncates the value.
    """
    for tag in ("span", "a"):
        m = re.search(
            rf">{re.escape(label)}:?\s*<[^>]*>.{{0,400}}?<{tag}[^>]*>(.*?)</{tag}>",
            page_html, re.S,
        )
        if m:
            return re.sub(r"\s+", " ",
                          re.sub(r"<[^>]+>", " ", html_lib.unescape(m.group(1)))).strip()
    return ""


def _download_agenda(event_id: str, event_guid: str, dest_dir: Path) -> Path:
    """Download and cache the agenda PDF for an event."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{event_id}-agenda.pdf"
    if dest.exists() and dest.stat().st_size > 0:
        logger.info("Agenda already cached: %s", dest.name)
        return dest
    url = f"{LEGISTAR_HOST}/View.ashx?M=A&ID={event_id}&GUID={event_guid}"
    logger.info("Downloading agenda from %s", url)
    r = HTTP.get(url, timeout=60)
    r.raise_for_status()
    dest.write_bytes(r.content)
    return dest


def scrape_event(legistar_url: str, *, agenda_cache_dir: Path) -> dict:
    """Scrape a MeetingDetail page and return enriched event metadata."""
    event_id, event_guid = parse_legistar_url(legistar_url)
    canonical_url = (
        f"{LEGISTAR_HOST}/MeetingDetail.aspx"
        f"?ID={event_id}&GUID={event_guid}&Search="
    )
    logger.info("Scraping Legistar event %s", event_id)
    r = HTTP.get(canonical_url, timeout=30)
    r.raise_for_status()
    html = r.text

    video_url = _decode_video_url(html)
    # "Council Chambers - City Hall Jointly with the Committee on X ..." --
    # the authoritative record of a joint hearing's co-committees, which
    # the agenda PDF does not always spell out.
    location = labelled_field(html, "Meeting location")
    agenda_path = _download_agenda(event_id, event_guid, agenda_cache_dir)

    return {
        "event_id": event_id,
        "event_guid": event_guid,
        "council_url": canonical_url,
        "agenda_url": (
            f"{LEGISTAR_HOST}/View.ashx?M=A&ID={event_id}&GUID={event_guid}"
        ),
        "agenda_path": agenda_path,
        "video_url": video_url,
        "location": location,
    }


# --- Calendar.aspx scraping ---------------------------------------------

CALENDAR_URL = f"{LEGISTAR_HOST}/Calendar.aspx"

# Each <tr class="rgRow" | "rgAltRow"> wraps a single meeting. The row's
# ASP.NET ID ends with `__<NN>`, and every <a>/<td> inside reuses an
# adjacent `ctlNN` (typically `__NN` * 2 + 4). We parse rows individually
# so per-row classes like `videoFileNotAvailableLink` stay attached to
# their event.
_ROW_RE = re.compile(
    r'<tr class="(?:rgRow|rgAltRow)"[^>]*id="ctl00_ContentPlaceHolder1_'
    r'gridCalendar_ctl00__\d+"[^>]*>(.*?)</tr>',
    re.DOTALL,
)


def _strip_html(s: str) -> str:
    """Drop tags + decode common entities so 'rgSorted' cells yield plain text."""
    s = re.sub(r"<[^>]+>", "", s)
    s = (
        s.replace("&amp;", "&")
        .replace("&nbsp;", " ")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&#39;", "'")
        .replace("&quot;", '"')
    )
    return re.sub(r"\s+", " ", s).strip()


def _parse_calendar_row(row_html: str) -> dict | None:
    """Pull the bits of one rgRow we care about. Returns None if no detail link."""
    detail = re.search(
        r'href="MeetingDetail\.aspx\?ID=(\d+)&amp;GUID=([A-F0-9-]+)',
        row_html,
        re.IGNORECASE,
    )
    if not detail:
        return None
    event_id, event_guid = detail.group(1), detail.group(2)

    body_match = re.search(r'_hypBody"[^>]*>([^<]+)</a>', row_html)
    body_name = _strip_html(body_match.group(1)) if body_match else ""

    # First "rgSorted" td in each row is the meeting date (M/D/YYYY).
    date_match = re.search(
        r'<td class="rgSorted">([^<]+)</td>', row_html, re.IGNORECASE,
    )
    event_date_iso = ""
    if date_match:
        try:
            event_date_iso = datetime.strptime(
                date_match.group(1).strip(), "%m/%d/%Y"
            ).date().isoformat()
        except ValueError:
            event_date_iso = ""

    # The "<em>...</em>" inside the location cell flags procedural rows
    # (e.g. "VOTE*" for vote-only sessions we want to skip).
    location_em = ""
    em_match = re.search(r"<em>([^<]*)</em>", row_html)
    if em_match:
        location_em = _strip_html(em_match.group(1))

    # Topic ("Description" column) sits in its own <td> between the
    # location cell and the meeting-details link. The location cell
    # always ends in <br /><em>...</em></td>, so we anchor there to
    # avoid getting confused by earlier <td> boundaries in the row.
    topic = ""
    topic_match = re.search(
        r"<br ?/?>\s*<em>[^<]*</em>\s*</td>\s*<td>([^<]*)</td>",
        row_html,
    )
    if topic_match:
        topic = _strip_html(topic_match.group(1))

    has_agenda = bool(
        re.search(r'_hypAgenda"[^>]*href="View\.ashx\?M=A', row_html)
    )

    # Video is available iff hypVideo carries an onclick handler with the
    # base64 URL. When unavailable the same <a> has class
    # "videoFileNotAvailableLink" and "Not available" text.
    video_url = None
    video_match = re.search(
        r'_hypVideo"[^>]*onclick="OpenTelerikWindow\([^"]*?URL='
        r'([A-Za-z0-9%+/=]+)',
        row_html,
    )
    if video_match:
        try:
            encoded = up.unquote(video_match.group(1))
            video_url = base64.b64decode(encoded).decode("ascii")
        except Exception as e:
            logger.warning(
                "Failed to decode video URL for event %s: %s", event_id, e,
            )

    council_url = (
        f"{LEGISTAR_HOST}/MeetingDetail.aspx"
        f"?ID={event_id}&GUID={event_guid}&Search="
    )

    return {
        "event_id": event_id,
        "event_guid": event_guid,
        "body_name": body_name,
        "event_date": event_date_iso,
        "location_em": location_em,
        "topic": topic,
        "has_agenda": has_agenda,
        "has_video": video_url is not None,
        "video_url": video_url,
        "council_url": council_url,
    }


def list_calendar_events() -> list[dict]:
    """Return all rows visible on the default Calendar.aspx view (~100 rows).

    Each dict carries the row's body name, ISO date, location <em>
    marker (e.g. "VOTE*"), topic blurb, agenda/video availability, the
    decoded Viebit URL when present, and the canonical MeetingDetail
    URL. Idempotency, skip filtering, and pipeline triggering all run
    off this single payload.
    """
    logger.info("Fetching Calendar.aspx")
    r = HTTP.get(CALENDAR_URL, timeout=30)
    r.raise_for_status()
    rows = _ROW_RE.findall(r.text)
    events: list[dict] = []
    for row_html in rows:
        parsed = _parse_calendar_row(row_html)
        if parsed:
            events.append(parsed)
    logger.info("Parsed %d calendar rows", len(events))
    return events


# --- Viebit duration probe ---------------------------------------------

VIEBIT_TIME_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s*-->\s*"
    r"(\d{2}):(\d{2}):(\d{2})\.(\d{3})"
)


def normalize_vtt_line(text):
    """Strip CEA-608 markers and collapse whitespace for dedupe comparison."""
    text = text.strip()
    text = re.sub(r"^>\s*", "", text)
    text = re.sub(r"\s+", " ", text)
    return text


def parse_viebit_vtt(vtt_text):
    """Parse a Viebit WebVTT and aggressively dedupe rolling caption frames.

    NYC Council's Viebit captions use CEA-608-style dual-line rolling
    captions: each timestamp range emits two cues (top/bottom of the
    on-screen display) and consecutive ranges share the line that just
    scrolled up. A sliding-window dedupe over the last few normalized
    lines collapses this into one segment per unique utterance.
    """
    cues = list(webvtt.from_buffer(StringIO(vtt_text)))
    cues.sort(key=lambda c: c.start_in_seconds)

    segments = []
    recent = deque(maxlen=6)
    for c in cues:
        text = normalize_vtt_line(c.text)
        if not text:
            continue
        if text in recent:
            continue
        recent.append(text)
        segments.append({
            "text": text,
            "start_ms": round(c.start_in_seconds * 1000),
            "end_ms": round(c.end_in_seconds * 1000),
        })
    return segments


# Share of a recording's minutes that must carry new caption text. Hearings
# normally caption nearly every minute; long recesses still leave well over
# half. The 2026-12-14 Education hearing had text for 19 minutes of 241.
MIN_CAPTION_COVERAGE = 0.4


def caption_coverage_of_vtt(vtt_text: str, seconds: int) -> float:
    """Share of a recording's minutes in which a new caption line starts.

    ``seconds`` is the end of the final raw cue. New lines are counted after
    deduplication, so a caption feed stuck repeating its last lines does not
    count as covered.
    """
    minutes = max(1, -(-seconds // 60))
    return min(1.0, len({s["start_ms"] // 60_000
                         for s in parse_viebit_vtt(vtt_text)}) / minutes)


def probe_viebit_captions(viebit_url: str) -> tuple[str, int | None]:
    """Check a Viebit recording's captions and return ``(status, seconds)``.

    ``status`` is ``"ok"`` (with the duration in seconds, from the VTT's
    final cue), ``"no-captions"`` (the page loaded but carries no caption
    track: the recording is up but not yet captioned, so the pipeline would
    fail on it), ``"partial-captions"`` (text for less than
    MIN_CAPTION_COVERAGE of the recording) or ``"error"`` (a network or parse failure: unknown, so the
    caller should not hold the hearing back on it).

    Reuses the same caption-URL regex `summarize_council_meeting.py`
    uses, so works for both `/watch?hash=...` and `/vod/?v=...` shapes
    of viebit URL.
    """
    try:
        r = HTTP.get(viebit_url, timeout=30)
        r.raise_for_status()
    except Exception as e:
        logger.warning("Viebit page fetch failed for %s: %s", viebit_url, e)
        return "error", None
    cap_match = re.search(
        r'"src"\s*:\s*"(https://[^"]+\.vtt[^"]*)"', r.text,
    )
    if not cap_match:
        logger.info("No caption URL on Viebit page for %s", viebit_url)
        return "no-captions", None
    caption_url = cap_match.group(1)
    try:
        v = HTTP.get(caption_url, timeout=60)
        v.raise_for_status()
    except Exception as e:
        logger.warning("VTT fetch failed for %s: %s", caption_url, e)
        return "error", None
    matches = list(VIEBIT_TIME_RE.finditer(v.text))
    if not matches:
        return "error", None
    last = matches[-1]
    h, m, s = int(last.group(5)), int(last.group(6)), int(last.group(7))
    seconds = h * 3600 + m * 60 + s
    try:
        coverage = caption_coverage_of_vtt(v.text, seconds)
    except Exception as e:  # unparseable: let the pipeline decide
        logger.warning("Could not measure caption coverage for %s: %s", caption_url, e)
        return "ok", seconds
    if coverage < MIN_CAPTION_COVERAGE:
        logger.info("Captions cover only %d%% of %s", round(coverage * 100), viebit_url)
        return "partial-captions", seconds
    return "ok", seconds


def fetch_viebit_duration_seconds(viebit_url: str) -> int | None:
    """The hearing duration in seconds, or None if it cannot be read."""
    return probe_viebit_captions(viebit_url)[1]
