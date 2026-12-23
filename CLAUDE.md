# Hearing Hearings

A static site summarising NYC Council hearings, paired with a Python pipeline that turns a YouTube recording + PDF agenda into a published summary page.

Personal project (not CBC). Deployed at [hearinghearings.nyc](https://hearinghearings.nyc).

## Relationship to hownycworks.org

Originally this product lived at `hownycworks.org`. In April 2026 it was spun out into its own self-contained repo + domain so it could be developed independently (subscription forms, search, filters, etc.) without coupling to the `hownycworks` umbrella.

Today:
- **hearinghearings.nyc** — this repo. The hearing summaries product. Everything here.
- **hownycworks.org** — a thin landing page listing projects, of which Hearing Hearings is the first. Separate repo at `~\Documents\hownycworks\`. Frozen until new projects are added.

The two sites share the Win95/XP-inspired design system (originally built in hownycworks and copied over), but have independent repos, Cloudflare Pages projects, deployments, and issue tracking.

## Directory layout

```
hearinghearings/
├── .env                        # ANTHROPIC_API_KEY (gitignored)
├── .venv/                      # local Python 3.12 ARM64 venv (gitignored)
├── requirements.txt
├── CLAUDE.md                   # this file
├── README.md
├── summarize_council_meeting.py   # pipeline entry point
├── reprocess_published.py         # batch rebuild all published hearings
├── scrape_record.py               # record layer: Legistar → data/ (no LLM, no cost)
├── summarize_matters.py           # plain-English matter titles + summaries (Sonnet 5)
├── refresh_record_nightly.py      # 19:00 record refresh, before discover_pending.py
├── data/                          # scraped record, TRACKED (see "Record layer")
│   ├── meetings/<event_id>.json   #   items, actions, roll calls
│   ├── matters/<file-slug>.json   #   status, sponsors, attachments, fiscal, history
│   └── matter_plain/<slug>.json   #   plain title + summary (summarize_matters.py)
├── word_bank.json                 # persistent transcript corrections (reference data, not tracked)
├── summarize.log                  # gitignored
├── Input/                         # cached agenda PDFs and transcript JSONs (gitignored)
├── content/                       # hearing markdown files (YAML front matter + summary + transcript)
└── site/
    ├── build.py                   # Jinja2 + markdown → static HTML
    ├── record.py                  # loads data/, derives members + committees
    ├── templates/
    │   ├── base.html              # shared window chrome, section nav, AI-disclosure footer
    │   ├── index.html             # listing page
    │   ├── hearing.html           # single hearing page (+ "The record" block)
    │   ├── _record.html           # shared record macros (record lists, type groups, filters)
    │   ├── matters.html / matter.html        # matters index + lookup; matter pages
    │   ├── members.html / member.html        # voting records
    │   └── committees.html / committee.html  # committee activity
    ├── static/site.css            # design system (Win95/XP palette, Inter + IBM Plex Mono)
    └── output/                    # built site, committed for Cloudflare Pages to serve
```

## Build and local preview

```bash
source .venv/Scripts/activate
python site/build.py
# then, from site/output/:
python -m http.server --bind 127.0.0.1 8001
```

Local preview **must** be via a served URL (`http://127.0.0.1:8001`), not `file://` — templates reference `/static/site.css` as an absolute path that only resolves under a served root.

### Windows ARM64 install

On this machine (Windows 11 ARM64), installing dependencies needs the constraints file:

```bash
pip install -r requirements.txt -c constraints-win-arm64.txt
```

Everywhere else, plain `pip install -r requirements.txt` is correct and gets a patched `cryptography`.

Without the constraint, pip resolves `cryptography` to 50.0.0, finds no `win_arm64` wheel (upstream published none after 46.0.3), downloads the sdist and tries to compile it — which needs a Rust toolchain that is not installed. `constraints-win-arm64.txt` caps it at 46.0.3, the last version with a wheel.

### Weekly dependency audit

`audit_dependencies.py` sweeps the **installed venv** against OSV and splits findings into ACTIONABLE (a patched version has a wheel for this platform), BLOCKED (fixed upstream but not installable here — the cryptography cap) and ORPHANS (installed, but nothing requires and no project code imports them).

```bash
python audit_dependencies.py           # full report
python audit_dependencies.py --quiet   # print only when actionable
```

**Retired 2026-11-01** along with the laptop nightly: the production run now installs fresh from
`requirements.txt` in GitHub Actions every night, so the venv drift this audit existed to catch no
longer reaches the live site, and Dependabot covers the manifest. The script is kept for the
laptop venv; run it by hand if you use that venv for manual runs. It was scheduled as Task
Scheduler task **`HearingHearingsAudit`**, Mondays 08:00, via `run_audit.ps1` → `audit.log`. When something is actionable it writes `AUDIT-ACTION-REQUIRED.txt` to the repo root (gitignored) and pops a desktop notification; a clean week is silent, and the flag file is deleted automatically once things are clean again. Retime with `Set-ScheduledTask`, **not** `schtasks /Change /ST` (that prompts for a password and hangs).

**Why local and not a cloud routine:** the point is to audit what is *installed*, which drifts independently of what `requirements.txt` declares. On 2026-08-07 the venv had vulnerabilities in seven packages — yt-dlp four months stale, pypdf carrying eight advisories while being entirely unused — while Dependabot reported one, because Dependabot only reads the manifest. A cloud agent gets a fresh checkout and a fresh install, so it structurally cannot see that drift.

**Do not move that pin back into `requirements.txt`, even behind a PEP 508 marker.** Dependabot parses `requirements.txt` and does not evaluate markers, so a marker-guarded `cryptography==46.0.3` still raised all seven cryptography alerts — confirmed against commit `5751134`, which Dependabot rescanned and left at 7 open. `requirements.txt` must never name a vulnerable version. Equally, do not rename the constraints file to anything matching `requirements*.txt`.

## Full-text transcript search

The index-page search box queries a prebuilt inverted index that `build_search_index()` in `site/build.py` writes to `site/output/search/`: `docs.json` (slugs sorted date ascending + slug tiebreak — **do not change the ordering**; it keeps doc indices stable so adding a hearing only appends) and `idx-<a-z|0>.json` shards mapping token → `[[docIdx, count]]`. The client JS in `site/templates/index.html` lazy-loads only the shards a query needs, shows exact mention counts, and fetches matching `transcript.txt` files to render a highlighted excerpt (with exact-phrase verification for multi-word queries). Search-as-you-type: the index lookup runs on every keystroke (no debounce); the final token matches any indexed token it prefixes ("jul" → "julie", "july") unless the query ends with a space/punctuation, which makes it exact; earlier tokens are always exact. Excerpt fetches sit behind a 150ms debounce.

Two invariants shared between Python and JS — keep them in sync if either changes:
- **Tokenizer**: `\$?\d[a-z0-9']*(?:[.,]\d[a-z0-9']*)*%?|[a-z0-9']+` (`SEARCH_TOKEN_RE` in build.py, `TOKEN_RE` in index.html). Decimal/comma/dollar/percent aware: `.` or `,` continues a token only when a digit follows ("12.7", "12,000" and "$12,345.67" are single tokens; "12.", "e.g." and "2026, 300" split), `$` attaches only when a digit follows ("$3.5"), a trailing `%` attaches to digit-led tokens ("50%"). **Dual indexing** (`search_token_variants()` in build.py): every numeric token is also indexed under its alternate spellings — `$`-stripped ("$12.7" → "12.7"), `%`-stripped ("50%" → "50"), comma-stripped ("12,000" → "12000"), comma-grouped ("12000" → "12,000") and leading-zero-stripped ("0943" → "943") — so a bare-number query in any spelling surfaces every spelling, while `$`/`%`-qualified queries match only qualified occurrences. The JS mirrors this in `tokenPattern()` (highlights any spelling) and dedupes comma/percent twins in prefix count merging. `$`- and digit-initial tokens share the `0` shard on both sides. Query tokens are always regex-escaped (`re.escape` / `escapeRegExp`) before interpolation.
- **transcript.txt header strip**: the files are CRLF; the JS separator regex must stay CRLF-tolerant (`\r?\n={16,}\r?\n`).

Rotating search-bar examples come from `SEARCH_EXAMPLE_CANDIDATES` in `build.py`, filtered at build time to phrases that actually occur in a published transcript.

## Summarizer pipeline

```bash
# Full run (YouTube)
python summarize_council_meeting.py <youtube_url> "Input/<agenda.pdf>" --title "Meeting Name"

# Viebit run (for hearings not uploaded to YouTube)
python summarize_council_meeting.py --viebit-url "<https://councilnyc.viebit.com/watch?hash=...>" "Input/<agenda.pdf>" --title "Meeting Name"

# Use cached transcript JSON (no fetch)
python summarize_council_meeting.py --transcript-json "Input/<cached.json>" "Input/<agenda.pdf>"

# Common flags
--viebit-url <url>    Viebit watch URL; use when the hearing isn't on YouTube. --title is
                      optional: without it, and with no agenda topic, the hearing is titled
                      by its date ("Meeting of September 9, 2026") and the slug is
                      committee + date.
--skip-fetch          reuse cached transcript
--skip-clean          bypass the cleanup step
--skip-summary SLUG   reuse existing page, update only transcript
--no-deploy           write markdown but skip build + git push (for batch mode)
--council-url <url>   Legistar MeetingDetail URL (renders as "View on council.nyc.gov")
```

Pipeline steps:
1. Fetch video metadata (title, duration) via yt-dlp (or skip when `--viebit-url`)
2. Fetch transcript — auto-generated YouTube captions (youtube-transcript-api) OR Viebit WebVTT sidecar (see "Viebit caption fetch" below)
3. Extract agenda metadata via Claude (committee, date)
4. Segment transcript into speaker turns via Claude (index-based, not text/timestamp)
5. Clean transcript via Claude (style rules: expanded contractions, no Oxford commas, no comma splices, periods over semicolons, ellipses for pauses, `CM` for Councilmember, capitalised Council/City/Bill)
6. Format speaker headers (Chair/CM/witness conventions)
7. Remove oath and public testimony sections (`remove_sections()`). Testimony is cut from the chair's "I now open the hearing for public testimony" or the decorum script ("I remind members of the public that this is a government proceeding") onward, tested per paragraph because segmentation usually merges the trigger into the previous turn. A trigger in the first fifth of the transcript is ignored with a warning. `--keep-public-testimony` keeps it. Until 2026-10-07 the test was per turn and missed in about 45 of 115 hearings; those published pages deliberately keep their testimony, so **a batch reprocess would now strip it and rewrite their summaries**
8. Generate structured summary via Claude Sonnet
9. Write markdown with YAML front matter to `content/<slug>.md` (fields: `committee`, `committee_slug`, `title`, `date`, `slug`, `duration`, `youtube_url`, optional `viebit_url`, optional `viebit_hash`, optional `council_url`)
10. Run `site/build.py` to regenerate `site/output/`
11. `git add/commit/push` → Cloudflare Pages redeploys

### Viebit caption fetch

`fetch_viebit_transcript()` covers hearings that don't get uploaded to YouTube. It GETs the watch page, regexes the WebVTT URL out of the embedded player config (`"src": "https://vbfast-vod.viebit.com/counciln/<hash>/<asset>.vtt"`), fetches the VTT (no auth), and parses cues. Viebit captions are CEA-608-style ALL-CAPS rolling captions with heavy dual-position duplication, so the parser keeps a sliding window of the last 6 normalized lines and drops repeats — collapsing ~24K raw cues to ~6K clean segments for a 3.5-hour hearing. Output shape matches YouTube exactly (`text`/`start_ms`/`end_ms`), so everything downstream is source-agnostic. Duration is derived from the last segment's `end_ms`.

### Viebit deep links (timestamp → moment in the video)

Viebit's player is video.js 8.x, and its bundles (`/vb/scripts/vod-*.js`, `vod-embedded-*.js`) read a `t` query param off the page URL and seek to it: `parseInt(t, 10)`, **integer seconds**, ignored unless `> 0`.

**The trap: only one of the two URL shapes can carry it.**

| Shape | `?t=` |
|---|---|
| `/watch?hash=<hash>&t=421` | **works** — served directly |
| `/vod/?s=true&v=<file>.mp4&t=421` | **silently dropped** |

`/vod/?v=<file>.mp4` is a *redirector*: it 302s to `/embed/vod?v=<hash>&s=true&d=false`, **rebuilding the query string from scratch**, so `t` never reaches the player and the video opens at 0:00. Legistar advertises this shape for most hearings (36 of the first 43), so it is the common case, not the edge case. Verifying that a `t` param "reaches the page" on one shape proves nothing about the other — check the *final* URL after redirects.

So timestamps always link to `/watch?hash=`, built from a **`viebit_hash` front-matter field** that sits alongside `viebit_url`.

**Why a separate field rather than normalising `viebit_url`.** `_video_fingerprint()` in `discover_pending.py` keys published hearings on the URL *shape* (`hash:<hash>` vs `file:<name>.mp4`) to dedupe joint-hearing siblings, and the two shapes are not interconvertible without a network lookup. Rewriting `viebit_url` to the `hash:` form would flip every published fingerprint while Legistar keeps advertising `file:`, breaking sibling dedup and risking re-publication. `viebit_url` must stay exactly as recorded.

Where the hash comes from: `player_hash_from_caption_url()` pulls it out of the caption URL (`…/counciln/<hash>/…`), which the pipeline already fetches — **zero extra requests**. `fetch_viebit_player_metadata()` returns it as `player_hash`, it is cached in `Input/<meeting>.json`, and `build_web_content()` writes it to front matter. Older caches without the key fall back to re-deriving it from `caption_url`.

**Linking happens at render time**, unlike the YouTube era where `timestamp_markdown()` baked the link into `content/*.md`. `link_timestamps()` in `site/build.py` rewrites bare `**(HH:MM:SS)**` lines against `viebit_timestamp_base(meta)`. Consequences:
- The summarizer writes plain `**(HH:MM:SS)**` for Viebit hearings. Nothing in the pipeline builds Viebit links.
- Legacy YouTube files already carry `[**(HH:MM:SS)**](…)` in their markdown; those lines don't match the bare-timestamp pattern and pass through untouched. The two eras coexist with no migration.
- The rewrite feeds `transcript_html` **only**. `transcript_text` — which produces both the `.txt` download and the search index — comes from the unlinked markdown, so 13K+ per-utterance URLs never reach either.
- A hearing with no usable hash renders unlinked timestamps rather than broken links.
- Fixing a wrong `viebit_hash` re-links every timestamp on the next `python site/build.py` — no content rewrite.

`backfill_viebit_hashes.py` adds `viebit_hash` to published hearings that lack it, reading the hash from the cached transcript JSON's caption URL where possible and otherwise following the `/vod/` redirect. It is idempotent and leaves `viebit_url` alone.

**Known behaviour:** the player binds its seek to the `playing` event, not to load, so the jump happens when playback starts — with autoplay blocked (the norm), the user presses play and it skips to the timestamp. Confirmed working 2026-08-04.

Cost: a few cents per meeting since 2026-11-01 (Haiku for the transcript, Batch API throughout); it was ~$0.15–0.40 on Sonnet alone, ~$35 in October 2026, about 70% of it transcript cleaning.

### Caching

Raw YouTube segments, speaker turns, and cleaned utterances are all cached as a single `.json` per meeting in `Input/`. To re-run a specific stage:
- Delete `utterances` key → re-segment speakers
- Delete `cleaned_utterances` key → re-clean transcript
- Keep everything → pipeline skips straight to summary

### Council roster + name validation

`council_roster.json` (repo root, **tracked**) is the definitive list of who currently sits on the Council: all 51 districts, plus every committee/subcommittee with its chair and membership. Since 2026-12-23 the nightly record refresh rescrapes it once it is 30 days old (`ROSTER_MAX_AGE_DAYS`; a failed scrape keeps the current file and is retried the next night, and a committee page that fails keeps its previous entry). Run it by hand to pick up a change sooner:

```bash
python refresh_council_roster.py    # scrapes council.nyc.gov, ~40 requests, ~30s
```

It prints a `CHANGED District N: old -> new` line for any seat that moved, so special elections show up in the diff. Because the file is tracked, a membership change is visible in the PR.

**Why it exists.** The Claude cleaning pass (step 5) does not just fix garbled captions — when a surname is badly mangled it substitutes a *plausible but wrong* member, including members who have left office, and the summary then propagates that into Action Points as fact. Real case (2026-07-21, event 1416200): raw Viebit caption `COUNCIL MEMBER OF WRESTLERS` → cleaned to "CM Bottcher's district", when the Chair had said **Restler** and Bottcher had left for the State Senate five months earlier.

`validate_member_names()` in `summarize_council_meeting.py` runs inside `publish_to_website()` on every run (including `--no-deploy`, so the nightly discover flow gets it). It scans the finished markdown for title-prefixed names — `CM X`, `Chair X`, `Council Members A, B and C`, `Speaker X` — and logs a WARNING for any not on the roster.

**The roster also feeds chair lookup.** `build_committee_chair_lookup()` resolves co-committee chairs on joint hearings (agendas only name the *lead* committee's chair) from three layers, lowest precedence first:

1. `council_roster.json` — every committee and subcommittee, broad coverage.
2. This archive's own `content/*.md` front matter — agenda-derived, so it preserves the name forms used elsewhere on the site (middle initials: "Rita C. Joseph", not the roster's "Rita Joseph"). Wins over the roster for that reason.
3. `committee_chairs_supplement.json` — manual overrides, highest precedence.

Keys are matched through `normalize_committee_name()` (folds case, spells out `&`, drops punctuation), because agendas write "Committee on Oversight **&** Investigations" while council.nyc.gov writes "**and**" — an exact-match lookup silently missed it.

Since layer 1 landed (2026-07-25) the supplement is a **pure override file and is empty**. Its five entries were verified redundant — removing them changed no lookup result — and adding the roster layer filled in 6 previously-blank co-committee chairs across published hearings. Only add to it to override what the roster and archive already produce.

**The roster also completes joint-hearing committees.** The agenda read (Claude) sometimes misses co-committees — three joint hearings in the week of 2026-09-18 published as single-committee. On `--legistar-url` runs, `scrape_event()` now returns Legistar's "Meeting location" field ("Council Chambers - City Hall Jointly with the Committee on Aging and the Committee on Finance"), and `add_joint_committees()` appends any co-committee named there that the agenda read missed, *before* the chair fill-in so those committees get chairs too. Fragments are matched to roster names rather than parsed (names contain commas and "and"), and Legistar truncates long locations mid-name ("…Mental Health and Substance."), so a unique prefix match counts. It only ever adds: budget hearings whose location says just "Jointly with the Committee on Finance" keep the extra co-committees the agenda's asterisk footnotes supplied.

**`chairs` is positional** — slot *i* corresponds to committee *i* in the pipe-delimited `committee` field. A chair in the wrong slot is a real bug; the roster makes it detectable (one was found and fixed on 2026-07-25, where Finance's chair sat in the Consumer and Worker Protection slot).

The name validator is **advisory, never blocking**: witnesses, agency staff, state officials and genuinely former members all legitimately appear with a title. Expect ~1–2 flags per hearing. When one fires, check the name against the **district numbers printed in the agenda PDF** (authoritative — the transcript is not), and confirm what was actually said in `Input/<meeting>.json` → `raw_segments`. Then add a correction to `word_bank.json`, keeping it **prefixed** (`"Speaker Menon"`, not bare `"Menon"`) — bare surnames over-match, and "phenomenon" contains "menon".

### Config constants (top of `summarize_council_meeting.py`)
- `ANTHROPIC_MODEL` (Sonnet 5.6 since 2026-12-23, 4.6 before: agenda reading and the summary,
  where the voice matters). It always thinks, and thinking counts towards `max_tokens`, so
  `summary_request()` adds `THINKING_ROOM`. An answer that is declined, cut off or empty is asked
  for again on `FALLBACK_MODEL` (4.6) and then fails the run (`complete_texts()`), so a blank
  summary is never published
- `TRANSCRIPT_MODEL` (Haiku 5.5: speaker segmentation, proper nouns, cleaning; ~30x cheaper)
- Segmentation retries (since 2026-12-23): the reply is held to `SEGMENT_SCHEMA`, and a chunk that
  cannot be parsed or is more than 10% unassigned is asked for once more on Haiku, then on Sonnet.
  Before that, about 3% of chunks silently became one unnamed ten-minute speaker
- Cleaning retries: Haiku sometimes leaves utterances out of a long batch. Only the missing ones
  are asked for again, once more on Haiku, then on Sonnet; nothing is published uncleaned. The
  "CM" rule is enforced in code. (The first version redid whole batches on Sonnet: 10 of 17 on
  the first cloud run, which cost most of the saving.)
- `USE_BATCH` / `BATCH_WAIT_MINUTES`: every stage goes through the Message Batches API at half
  price; a batch unfinished after 45 minutes is cancelled and its requests sent directly.
  `--no-batch` sends everything directly (a manual run you are waiting on).
- `MAX_TRANSCRIPT_CHARS` (summary chunking)
- `MAX_SEGMENT_CHARS` (segmentation batch)
- `MAX_CLEAN_CHARS` (cleanup batch)
- `SEGMENTATION_VERSION` (bump to invalidate speaker caches)

### Batch reprocess

`python reprocess_published.py` rebuilds every published hearing from its cached `raw_segments`, then does a single deploy at the end. Use after changing style rules or template logic.

## Record layer

`scrape_record.py` builds a structured record of **what the Council decided**, separate
from the transcript-derived summaries. Pure scraping — no Anthropic calls, no API key,
nothing to pay for. Built 2026-09-13 (phases 1–4).

```bash
python scrape_record.py                 # every meeting in the archive
python scrape_record.py --since 2026-09-01
python scrape_record.py --limit 5 --dry-run
python scrape_record.py --skip-fiscal   # skip the Fiscal Impact downloads
```

**The model, in one sentence:** a **Matter** has **Actions** taken at **Meetings**, and
each Action may carry **Votes** by **Members**.

"Bill" is the wrong noun — Legistar's word is **matter**, and Introductions are under
half of them (204 Int, 115 Res, 58 Oversight, 51 Land Use, 7 Mayor's Message across the
archive). Land Use is the entire substance of every Zoning hearing.

### Where the data comes from

Everything is scraped; `webapi.legistar.com` returns **403** on every endpoint.

| Fact | Source |
|---|---|
| Items on an agenda, action, result | `MeetingDetail.aspx` |
| Roll call, named, per member | `HistoryDetail.aspx` (linked from an `onclick`, not an href) |
| Matter status, sponsors, history | `LegislationDetail.aspx` — **410s without its GUID** |
| Committee reports, fiscal statements, bill text | `View.ashx?M=F` |
| Official minutes (roll call, canonical spellings) | `View.ashx` — PDF, ~33pp |
| Recording, duration, deep-link hash | `councilnyc.viebit.com/vb/public/vod` — `id` **is** the watch hash |

Meetings are discovered from published hearings' own `council_url` front matter plus the
`Calendar.aspx` window, so **no ASP.NET date-range postback is needed**. The calendar
holds ~100 rows, about a month of past meetings — anything older is unreachable there.

### Gotchas

- **`data/` is tracked on purpose.** One small JSON per entity means a nightly run shows
  up as a readable diff (`status: Committee → Enacted`) rather than an opaque blob.
- **Attachments are never committed.** Cached under `Input/legistar_docs/` (gitignored)
  and linked out to Legistar. 2,831 documents would bloat the repo.
- Fiscal Impact Statements are mostly `.docx` served as `application/msword` (stdlib
  `zipfile` reads them); **four are PDFs** and go through `pdfplumber`. 116 of 118 parse;
  the rest say "[See Below]" and store nothing rather than a guess.
- **Member names need normalising**, not more data: folding diacritics and middle
  initials matches all 51 to their district ("Elsie Encarnación"/"Encarnacion",
  "Kamillah Hanks"/"Kamillah M. Hanks" — the initial sits on either side).
- **Matter numbers auto-link in summary prose; member names link only on exact matches**
  (`member_name_linker()` in `site/record.py`, since 2026-11-01, at the user's request): a
  current member's full name, or a title ("CM", "Chair", "Speaker", "Council Members A, B and
  C") followed by a surname unique among current members. Transcript spellings are
  caption-derived, so a garble that spells another real member (Wong/Zhuang) still mislinks;
  the user accepted that risk. Transcripts themselves are never linked.
- Vote sessions get record-only pages at `/meetings/<event_id>/`, rendered with
  `hearing.html` minus summary/transcript. A meeting that gains a published hearing loses
  its record-only page automatically and its items render as the hearing page's "The
  record" block instead. There is no `/meetings/` index (it 301s to `/` via `_redirects`).

### How the site presents it (redesigned 2026-09-28)

- **One Hearings list** on `/` holds every event: summarised hearings, vote sessions
  (titled "Vote: <plain title> + N more") and **upcoming meetings** (rows in a lighter grey).
  Upcoming means the next days that *have* meetings, however far off, so after the summer
  recess September's first hearings show (`upcoming_days()` in `site/record.py`, since
  2026-11-03): the next meeting day is always shown in full, and the day after joins it only
  when the first day has fewer than 5 meetings and the two together are at most 6 (3 + 3 shows
  both; 5 + 1 shows just the 5). `scrape_record.py` fetches future meetings in date order until
  it has two days with live (not deferred) meetings. An upcoming meeting is listed even when it has no listable items (agenda not posted yet, titled "Agenda not yet posted"; or only nominations, which are excluded paperwork types, titled "Nominations: …"). Until 2026-11-05 such meetings were dropped, so the list showed no upcoming rows at all whenever the next meeting days were Land Use (agendas posted late) or Rules. A "Meeting ▾" column filter switches between them. The nav is Hearings,
  Matters, Members, Committees.
- **Left out entirely:** deferred meetings (`agenda_status == "Deferred"`; they never
  happened), upcoming meetings beyond those days, and "process only" meetings (held, unsummarised,
  no vote: items only held over). Matter types Communication, Mayor's Message, Commissioner
  of Deeds and N/A are excluded as paperwork (`EXCLUDED_TYPES` in `site/record.py`).
- **One row per matter per meeting**: Legistar's heard/amended/approved rows (and the Stated
  Meeting's duplicate General Orders listing) collapse to the most decisive action
  (`collapse()` / `action_rank()`). LU applications and their companion resolutions are
  joined (by "L.U. No." or the ULURP number) and shown as one row "LU x with Res y".
  Since 2026-09-29 the resolution is **folded into the application** everywhere (`folded` in
  `load_records()`): it has no matter page or Matters row (its URL 301s to the LU via
  `_redirects`), its extra documents appear on the LU page, and its duplicate roll call is not
  counted in members' votes (it had been double-counting 51 votes per decision). The LU is kept,
  not the Res, because the LU carries the full history and exists from referral onwards.
- **T-numbers fold into their real matter** (`_preconsidered_aliases()` in `site/record.py`,
  2026-11-01). Legistar numbers a preconsidered item T2026-xxxx and gives it an Int/LU/Res number
  on introduction, leaving two matters with one title; a joint oversight hearing also gets one
  T-number per committee. The T-number's history and documents merge into the real matter (or the
  lowest T-number of a joint set), agenda items are shown under the real number, and the old URL
  301s. Exact title + type match only; a T-number matching several real matters is left alone.
  Oversight items read "Hearing held", not "Closed".
- **Votes live on matter pages only** (2026-11-01). Hearing pages have no roll-call section:
  their record groups into dropdowns by matter type whenever the meeting voted (or has more
  than 12 items), and each tally ("39–10") is underlined with a pop-up naming everyone who
  did not vote yes (`vote_tip()`). On a matter page each history line with a roll call has
  its bracket as a toggle that opens every member's vote beneath it (`vote_rows()`); the rest
  of the row links to the meeting. There is no separate Votes section.
- **Five plain matter types** (`matter_type_label()` in `site/record.py`): Proposed law (Int),
  Land use (LU applications + call-ups), Approval (resolutions that decide something:
  budget, tax rates, appointments, funding, SEQRA findings; matched by `APPROVAL_RE` on the
  official title), Resolution (statements: "calling on", "declaring"), Oversight. Legistar's
  own `type` is untouched and still drives logic.
- Column filters are **faceted**: each column's options and counts narrow to what the search
  and other columns leave.
- **Record tables paginate at 20** (`data-page-size` on the table, handled by `table-filter.js`).
- **Plain English everywhere**: `PLAIN_ACTIONS` maps Legistar action wording (hover shows
  the original); `matter_stage()` gives five stages for every type: In committee → Passed
  committee → Passed Council → Law (bills only), plus Closed. Oversight items are In committee
  until their hearing and Closed after (Legistar files them the same day). Matter history
  and hearing record tables show three columns; the vote score follows the action after a
  comma ("Passed Council, 50–0"). `PLAIN_ACTIONS` has ~14 phrases and never repeats the body
  ("Heard" covers Legistar's "Laid Over", always recorded with a same-day hearing). What
  happens next is `stage_note()`: a bracket after the stage ("In committee: heard, awaiting a
  vote", "Closed: withdrawn", "Passed Council: with the Mayor") and after each hearing-page
  record line ("Heard (now: law, …)").
- **A hearing's record and a matter's history always agree**: per (date, body) the more
  decisive of Legistar's history step and the meeting's own item wins, and both views show
  it (Stated Meeting agendas say "Referred" where the history says "Introduced"; histories
  lag a meeting by a day or so).
- **Matter timelines** come from Legistar's own history, one row per body per day; joint
  hearings merge into one "Joint hearing: A, B, C" row; future-dated steps show "Scheduled:".
- **Member pages** (2026-11-01): header shows votes cast, % present and **% against their
  party** (of roll calls where the rest of their party leaned one way, how often they voted the
  other way; abstentions, absences and party ties excluded). The "% against their party" link opens
  an "Against their party" dropdown listing those votes. Sections: Committees, Bills sponsored
  (Primary sponsor / Co-sponsor dropdowns, stage in brackets), Voting record (one closed
  dropdown per month; each line is date, number, title, the hearing record's outcome wording in
  brackets, then the member's vote; `.vote-list` grid in site.css).
- **Committees page** (2026-11-06): "City Council, committees and subcommittees." text links under
  the heading, like the Matters page's type links. They set `?kind=` on a hidden Kind column
  (`body_kind()` in `site/record.py`: City Council is the Stated Meeting body plus the Committee
  of the Whole), which `table-filter.js` filters like any column.
- **Hearing pages** link each committee name in the header to its committee page.
- **Members** show party, borough and a short neighbourhood list, from the council.nyc.gov
  districts page (`refresh_council_roster.py` now stores them in `council_roster.json`).
- **Tables** share `site/static/table-filter.js` (search box, Explorer-style column filter
  popovers, `data-sort` A–Z/Z–A, filter state in the URL), rotating "try …" examples). The
  examples are listed per page in the `filter_header()` call (Matters, Members, Committees and
  each committee's matters); the script drops any that match no row of that table before
  rotating, so pick phrases that are not substrings of common words ("rent" hits "current",
  "ICE" hits "office").
- **Back links**: the fixed parent link, plus "← Back to <page>" only when the referrer is a
  different page from the parent (query strings ignored); names via sessionStorage.

### Plain-English matter titles and summaries (`summarize_matters.py`)

Each matter gets a uniform title ("Law to ban the fastest e-bikes", "Resolution urging…",
"Hearing on…", "Zoning text change for…") and a summary of at most three sentences, written
by **Claude Sonnet 5** from the matter's Legistar documents (Council bill summary, bill text,
committee report; downloaded to `Input/legistar_docs/`). Stored in `data/matter_plain/<slug>.json`
(tracked) with an input hash, so only new or changed matters are regenerated. The site uses
the plain title everywhere (official title on the matter page and on hover) and shows the
summary as "In brief", labelled AI-written.

```bash
python summarize_matters.py --count        # free: fetch docs + exact token count + cost estimate
python summarize_matters.py --sample 10    # a few synchronously, printed for review
python summarize_matters.py --batch        # everything missing via the Batch API (half price)
python summarize_matters.py --collect <id>
python summarize_matters.py --new          # nightly
```

Backfill of 565 matters on 2026-09-28 cost $3.73 via the Batch API. Nightly cost is cents.
Changing `SYSTEM` or `PROMPT_VERSION` regenerates everything on the next run.

### Nightly run: GitHub Actions, record refresh then new hearings

Since 2026-11-01 the nightly job runs in **GitHub Actions**, not on the laptop:
`.github/workflows/nightly.yml`, daily at 23:30 UTC (19:30 New York in summer), plus a manual
"Run workflow" button with a `limit` input. A second schedule, **daytime checks** every hour on
weekdays (14:17–22:17 UTC; hourly since 2026-11-06 because GitHub dropped about four in five of
the two-hourly runs), runs only the new-hearings stage so a hearing goes live soon after its
recording appears; it skips the record refresh and does not save the Legistar cache
(`RECORD_REFRESH` in the workflow, keyed on the cron string). A check that finds nothing calls no
API and pushes nothing. GitHub is the home of the project; the laptop clone
is a backup and a place to work by hand. The laptop's Task Scheduler tasks
(`HearingHearingsDiscover`, `HearingHearingsAudit`) are disabled. Public repo, so Actions
minutes are free.

**How problems surface** (since 2026-11-06; before that a hearing that failed every run still
left the run green, and nobody was told):

- A hearing whose pipeline **fails** (anything but the Council not having posted it yet) fails
  the run, so GitHub emails the owner. It is retried on the next run.
- A hearing held on an **earlier day** that is still **waiting on the Council** goes into one
  GitHub issue, **"Hearings waiting to be published"** (label `hearings-waiting`), maintained by
  `update_waiting_issue()` in `discover_pending.py`. Opening it and each comment naming a newly
  stuck hearing notify the owner; later runs only edit the list, so one stuck hearing is one
  email. It closes itself when the list is empty. To give up on a hearing, add its event ID to
  `discover_skiplist.txt`. Every run also writes the list to its job summary.
- **Partial captions** also wait (since 2026-12-23): `probe_viebit_captions()` holds a recording
  whose captions have new text in under 40% of its minutes (`MIN_CAPTION_COVERAGE`). The
  2026-12-14 Education hearing was published from 19 minutes of captions out of 241 and left that
  way at the user's request. A meeting held mostly in closed session is held too: publish it by
  hand or add it to the skiplist.
- "Waiting" means: no recording linked on Legistar, or a recording with **no captions**. The
  caption check (`probe_viebit_captions()` in `council_scraper.py`) runs during discovery, so an
  uncaptioned recording neither costs a Claude call nor takes one of the run's `--limit` slots.
  Until 2026-11-06 two uncaptioned Oct 22 recordings were retried first on every run, taking 2
  of the 3 slots and delaying other hearings.
- **Joint-hearing siblings** are not waiting either. Legistar keeps one event per committee and
  often links the recording on only one, so the other shows "no recording" forever. A no-recording
  event whose committee is named in the `committee` field of a hearing published that same day is
  counted as published (`published_committees_by_date()` in `discover_pending.py`, since
  2026-11-22; before that, issue #92 listed the two Nov 20 joint hearings' siblings as waiting).
- **Deferred** meetings (from `data/meetings/*.json`, `agenda_status == "Deferred"`) are not
  waiting: they never happened. They are most of what Legistar shows as "no video": on
  2026-11-06 all 10 such past meetings on the calendar were deferred.

What was checked on 2026-11-06 and ruled out as faster sources (probed from GitHub Actions):
**YouTube** answers every request from GitHub's runners with "Sign in to confirm you're not a
bot", so the pipeline's YouTube fallback cannot work in the cloud. **Viebit's catalogue**
(`/vb/public/vod`) returns only its 20 oldest recordings (2012 onwards) and ignored every search,
sort and paging parameter tried. Viebit does sometimes have a recording well before Legistar
links it (Children and Youth, 2026-10-27: on Viebit with captions that evening, linked on
Legistar on 2026-11-05), but without a usable catalogue there is no way to find it first.

It keeps the **whole site** current in two stages, both pushing **straight to master** (live
with no review):

- **Record refresh** (`refresh_record_nightly.py`): matters, votes, vote sessions and the next
  one or two days' upcoming meetings.
- **New hearings** (`discover_pending.py --publish`, up to 3 per run): each new recording is
  summarised and committed to master directly. There are no `pending/*` branches or PRs any
  more; without `--publish` the script still has the old branch-and-PR behaviour for manual use.

What the cloud run needs that is not in git: the `ANTHROPIC_API_KEY` secret, and
`word_bank.json` (kept out of the public repo) as the `WORD_BANK_GZ_B64` secret, which the
workflow decodes before running. After editing `word_bank.json` locally, refresh the secret:
`gzip -c word_bank.json | base64 -w0 | gh secret set WORD_BANK_GZ_B64`. `Input/legistar` and
`Input/legistar_docs` persist between runs through `actions/cache`; everything else in `Input/`
is rebuilt each run.

The record refresh does this:

1. Sync master to origin (tree must be clean, else it exits and changes nothing).
2. `scrape_record.py --refresh`: re-fetches meetings from the last 7 days, the next
   one or two days' upcoming meetings, and every matter not in a settled status; the rest from the HTML cache
   (~650 requests, ~5 min). Note the plain `scrape_record.py` serves **everything** from
   cache; use `--no-cache` for a full re-check (~2,100 requests, ~18 min).
3. `summarize_matters.py --new` (failure is non-fatal), one half-price batch; anything unfinished
   after 45 minutes is sent directly. Then the monthly roster refresh, when due.
4. Rebuild; commit + push to master only if `data/` or the roster changed.
   All Legistar, Viebit and council.nyc.gov requests go through `http_session()` in
   `council_scraper.py`, which retries dropped connections, 429s and 5xx for about a minute. It
   does not retry 404 or 410, and will not outlast a real outage (Legistar, 2026-12-07 to 12-11).
5. Merge master into every open `pending/*` PR branch and rebuild it, so PRs never conflict
   with master on generated `site/output/` files.

Any failure resets the tree to where it started, so it cannot strand a dirty tree for discover.

## Deployment

**Never commit personal details or secrets.** Keys live only in `.env` (gitignored). A local
`.git/hooks/pre-commit` (not versioned; recreate it on a fresh clone) refuses commits that add
the owner's email, API-key/token patterns, private keys, or `.env`/`.wrangler` files. On
2026-09-28 the whole history was rewritten with `git-filter-repo` to remove the owner's email
and Windows username (they had been in this file since the first commit) and a `.wrangler`
cache, then force-pushed. **Every commit hash before `666a0d4` changed**; hashes quoted in older
notes and memories refer to the pre-rewrite history.

**Static assets are version-stamped.** `base.html` links `site.css` and `table-filter.js` with
`?v=<content hash>` (`asset_version()` in `build.py`), because Cloudflare serves `/static/` with
a 4-hour browser cache and a restyle otherwise shows new pages with the old stylesheet.

- GitHub: `whiffythesheep/hearinghearings` (public repo)
- Host: Cloudflare Pages, build output dir = `site/output/`, no build command
- DNS: Cloudflare (`hearinghearings.nyc`)
- Trigger: any push to `master` auto-deploys; PR branches get preview deployments

**To diagnose "the site isn't updating":** check the live site actually changed after a push
(never assume; `curl` needs a browser `-A` user agent or Cloudflare returns 403). Then look for a
`Cloudflare Pages` check on the commit (`gh api repos/whiffythesheep/hearinghearings/commits/master/check-runs`).
A failed check means read the build log. **No check at all** means GitHub is not notifying
Cloudflare: confirm the account is public
(`curl -o /dev/null -w '%{http_code}' https://github.com/whiffythesheep`, 404 = hidden) and that
"Cloudflare Workers and Pages" is still listed under GitHub Settings → Applications → Installed
GitHub Apps.

**Past outage, 2026-09-23 to 2026-10-06 (resolved).** GitHub flagged the `whiffythesheep`
account, hiding the profile and repo from everyone but the owner, so Cloudflare's builds failed
with `remote: Repository not found` and the live site froze. GitHub lifted the flag on
2026-10-06, but deploys did not resume by themselves: the flag had also **removed the Cloudflare
GitHub app from the account**, so pushes triggered no build and the Pages project showed an
"internal issue with your Git installation" banner. The fix was to reinstall the app from
Cloudflare (Workers & Pages → Create application → Pages → Import an existing Git repository →
add the GitHub account), stopping before the step that creates a project. The existing project
reconnected and the next push deployed. If it recurs: while the account is hidden nothing on
the Cloudflare side helps, so wait for GitHub. Never delete or disconnect the existing Pages
project or create a second one, and do not reintroduce wrangler direct uploads or Cloudflare API
tokens (a one-night stopgap was removed at the user's request).

`site/output/` is **committed** to the repo (not gitignored) — this is how Cloudflare Pages serves the pre-built site without running a build step.

## Email

There is no email list. The MailerLite sign-up form and all subscriber-email code
(`--send-email`, `--skip-preview`, the campaign builder) were removed on 2026-11-01: nobody had
been sent an email since May 2026, and keeping a list meant needing a privacy policy. The only
email on the site is the title-bar ✉ / footer "send corrections via email" link to
`email@hearinghearings.nyc`, which Cloudflare Email Routing forwards to the owner. That does not
depend on MailerLite.

## Inherited standards

- Excel naming (`YY.MM descriptive name`), formatting (Aptos Narrow 11, Notes/Raw tabs) from `~/.claude/CLAUDE.md` still apply for any spreadsheet outputs
- Style rules for transcripts documented in-line in the summarizer prompt; see memory `project_transcript_style_rules.md`
