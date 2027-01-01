# YouTube drip runbook

For the person (or Claude session) running `scripts/youtube_drip.py` on
the dedicated Mac. Plain language on purpose. Read it once; then the
commands below are all you need.

## What it does

YouTube blocks requests from our Render servers, so every YouTube job
runs from a home or office internet connection. This one process does
all three jobs, slowly and steadily, so YouTube never sees a burst:

| Lane | What it works on | What it does | Pace |
|---|---|---|---|
| captions | pages on the site waiting for a transcript | asks YouTube for the video's captions and puts them on the page; if the channel disabled captions, marks the page so nobody asks again. A page with no title (a link someone added on the site) also gets its title, date and government from the same check (WO-2084) | one page every 3–4 minutes |
| feed | the YouTube lines in `scripts/tier3_auto_transcription_queue.txt` (the GitHub feed leaves these alone, WO-1064) | turns each into a site page (same checks as the GitHub feed). The transcript comes in the same step when YouTube has one (and then there is no length check, WO-1991); the captions lane catches the ones that missed | same budget |
| audio | readers' "Request Transcript from Audio" presses on YouTube meetings first (WO-1969), then pages whose video plays but whose captions could not be used (WO-2005: captions disabled or an empty track; not a removed/private video, a live event that has not started, or a timeout). The captions lane takes an English track first (any variant, such as en-US), else a track in a language the government meets in: French for Quebec, New Brunswick and French-majority Ontario, Spanish for Puerto Rico (WO-2029, read from the page's `gov_id`). When every track's label is unexpected, the lane fetches the first track anyway (the one fetch it always made) and reads the text: if it is plainly English (`looks_like_english()`), it is kept with language `en`, because YouTube's label can be wrong (two real pages had English text labelled `ru`). Otherwise the video comes here: on 2026-12-14 the old any-language rule saved 7 English meetings whose YouTube auto-captions had misheard them as Dutch, Spanish or Thai. On start the drip also queues a page whose saved captions were in such a language and that the Archive wants again (marked garbled). On every start the drip queues pages the captions lane already tried for a Whisper reason, and gives pages that failed only for lack of English captions back to the captions lane once. It reads the Archive and its own logs for this, with no YouTube request; two start lines in `drip.log` give the counts | downloads the audio and transcribes it with Whisper on this Mac | at most 3 downloads a day (raise only after a week without a block); reader requests are taken first and may use all of them (WO-2091). The day's downloads are spread out: one every 24 h ÷ `--audio-per-day` (4 h at 6), timed from the last download (WO-2087). A page skipped before any download (no media found) does not use a slot (WO-1992). When a page's own source has no media, the lane uses the page's stored YouTube video instead. On start the drip also gives each page skipped that way before 2026-12-11 one more try, once (WO-2010; `audio_prefix_retried` in the state file; a `drip.log` start line names the pages) |
| vimeo | pages on the site waiting for a transcript, `video_format=vimeo` (WO-1147, 2026-09-27, **opt-in — not in the default `--lanes`**) | resolves the video locally through the Vimeo adapter, the same way a real browser would, and either puts the real captions on the page or records a permanent "no captions" marker. **WO-1997**: Vimeo's human check on one video no longer pauses the lane (only an HTTP 429 does). That video is checked against robots.txt first; if every path is disallowed it goes to `scripts/vimeo_robots_disallowed_queue.txt`; captions the headless browser reads are kept; with none, it goes to the Vimeo Whisper lane (`vimeo-audio` in the log). See "The Vimeo Whisper lane (WO-2035)" below for its pace, its retry limits and its one-page-per-government rule | its own process and its own gap (default 180s); both Vimeo lanes share one Vimeo gate (below) |
| direct | the non-YouTube, non-Vimeo lines in `scripts/tier3_auto_transcription_queue.txt` (WO-1168, 2026-09-29, **opt-in — not in the default `--lanes`**) | turns each into a site page the same way the `feed` lane does, straight from this Mac's office connection — only while the cloud workers have fewer than `--direct-low-water` (default 10) non-YouTube, non-Vimeo pages still waiting for a transcript | its own process and gap (default 180s, as before); makes no YouTube request |

## One gate, three processes (WO-1990)

The YouTube drip's only shared limit is the **YouTube gate**: one turn
about every three to four minutes, one YouTube fetch per turn. That pace
ran five hours on 2026-09-11 with no block, where the old once-a-day burst
was blocked after 9–38 pages. Lanes do not otherwise hold each other up:

- Captions go first, then new queue lines, then an audio download, and
  leads fill the turns left over.
- A lead that looks like a meeting is added as a page on the next turn
  (WO-1991). If that cannot finish (a block, a failed ingest, a YouTube
  error), its line goes to the local buffer that `advance` folds into the
  queue. A "page needs to be reloaded" error never consumes a line or a
  lead; it is retried 4 hours later, and 5 in a day raise an alert.
- A lead that needs a second fetch (the video is not a meeting, so the
  drip looks at its channel) waits a gap before the second one. So does the
  channel listing after a dead video.
- The `audio` lane's turn is the download. Whisper then runs in the
  background, one job at a time, while the other lanes carry on.
- A lane that fails before picking an item (the Archive refusing a request,
  say) is logged and skipped; the lanes after it still run. The drip pauses
  only when a lane failed and nothing else had work.

**`vimeo` and `direct` each run as their own process**, with their own
state, lock, log and gap, so neither can hold up the YouTube gate. The
drip refuses to start if you put them in the same `--lanes` as the
YouTube lanes (`vimeo` may be paired with `feed`, which then feeds only
Vimeo lines).

| Process | Command (after `caffeinate -is .venv/bin/python scripts/youtube_drip.py`) | State folder |
|---|---|---|
| YouTube | `--lanes captions,feed,audio,leads` | `~/.rtr/youtube_drip/` |
| Vimeo | `--lanes vimeo,feed` | `~/.rtr/vimeo_drip/` |
| Non-YouTube adds, and Whisper for resting pages | `--lanes direct,resting` | `~/.rtr/direct_drip/` |

The `resting` lane (WO-2048) runs only in the direct process. It takes
Archive pages that rest after failed Render jobs, on hosts no other lane
owns (not YouTube, Vimeo or Viebit), and runs Whisper on this Mac: one job
at a time, `--resting-per-day` (default 6) a day, one page per government,
none for a government already covered. Each page is tried once (twice if
the job raises or times out); results are in `resting_done` in the state
file. A job that ends before Whisper runs (no source, unreadable media, a
clip too short, silence) gives its daily slot back (WO-2052).

The Vimeo and `direct` processes install `youtube_fetch_guard`, so they
make no YouTube request. A `direct` line that turns out to embed YouTube is
written to `~/.rtr/youtube_drip/needs_youtube.txt`; the YouTube drip's
`feed` lane takes it in a gate turn. `advance` reads all three state
folders. On first start, the new processes copy what the combined drip had
already done.

**Why Vimeo needs this Mac at all.** As of 2026-09-26, Render's own cloud
IP gets a challenge page on every Vimeo caption fetch (see `BACKLOG.md`'s
"Vimeo blocks Render" entry). `app/platforms/vimeo.py` works from an
ordinary residential/office IP, so the Vimeo process fetches here and
pushes to the Archive.

**Why there is a `direct` process.** Most of
`scripts/tier3_auto_transcription_queue.txt` is Granicus, Cablecast and
similar hosts that refuse GitHub Actions' IP addresses (HTTP 403). The
`direct` process adds those pages from this Mac's connection, only while
the cloud workers have fewer than `--direct-low-water` (default 10)
non-YouTube, non-Vimeo pages waiting.

**A line the GitHub feed keeps isn't always this Mac's job.** The feed
tags a kept line in `tier3_auto_transcription_queue_feed_log.csv` two
ways: `YOUTUBE` (this Mac's feed lane, above) and, since WO-1143
(2026-09-27), `NOT-REACHABLE-FROM-GITHUB` for a Granicus/Cablecast/Swagit
line that 403s to GitHub's IP but works fine from an ordinary connection
(no YouTube involved at all). The drip doesn't claim those — they just
sit in the queue and get retried by GitHub each cycle. If one needs to
become a page sooner, run `scripts/feed_tier3_auto_transcription.py`
by hand from any non-GitHub-Actions machine (this Mac included) — the
same code succeeds there because it isn't GitHub's IP doing the asking.

When YouTube does block ("too many requests", "sign in to confirm you're
not a bot"), the process pauses everything for 15 minutes, then 30, 1
hour, 2 hours, 4 hours, and tries again. A success resets that ladder.
This is routine. Do nothing.

Any other error (the Archive not answering for a moment, say) is logged
as `tick failed (N in a row)` and the process tries again five minutes
later. It does not exit. This is also routine.

## Rules

1. **One drip per internet connection.** Two Macs on the same office
   connection share one YouTube budget. If this one is running, the other
   Mac must not run the daily caption job or any YouTube script.
2. **Don't change the pacing.** Faster is how the daily job got blocked
   every morning. If it seems slow, that is the design.
3. **The drips pull `main` themselves (WO-2047); run `advance` (below)
   once a day** so the queue file stays honest.
   - **What happens on its own.** Between two turns, at most once an hour,
     one of the three drips (whichever holds `~/.rtr/drip_update.lock`)
     runs `git fetch origin main` in the drip worktree and fast-forwards
     it. The probe CSV, which this Mac rewrites, comes out as main's lines
     first, then every line only the local copy has; a row main removed
     stays removed. The old local copy is saved in
     `~/.rtr/drip_update_backups/` first. A tracked file whose local copy
     is the same as main's is fine too. The queue files are read from disk
     every turn, so new lines are used on the next turn.
   - **New code.** When a `.py` file a drip imported changed (or a data
     file under `app/`), that drip restarts itself with the same command.
     It waits for a safe point: the end of a turn's wait, with no Whisper
     job running. While it waits, no new Whisper job starts. The pid stays
     the same, so `caffeinate -is` keeps the Mac awake. `drip.log` shows
     `self-update: updating the worktree <old> -> <new>` before an update
     and `self-update: restarting on new code <old> -> <new>` before a
     restart, then a new `drip start` line with `code=<commit>`.
   - **The ALERT case.** If the update needs anything more than a
     fast-forward plus that CSV merge (another local edit, a staged
     change, a `drip-local` with its own commits, a fast-forward git
     refuses), nothing changes and the drip writes `!!! DRIP ALERT:
     self-update refused: <why>` to `drip.log` and `alerts.log` (once a
     day for the same reason). The dashboard turns the drips yellow once
     the worktree is over 24 hours behind.
   - **The manual fallback** (after an ALERT, or with `--no-self-update`):
     in `~/rtr-deeplink-drip-worktree`, fix what the ALERT names, then
     `git stash`, `git merge --ff-only origin/main`, rebuild the probe CSV
     as main's lines plus every local-only line, `git stash drop`, and
     restart the drips between jobs.
4. **The audio lane shares the CPU** with any manual Whisper run on this
   Mac (a tier-3 batch never touches YouTube, so that is the only
   interaction). Start the drip with `--lanes captions,feed` during a big
   manual run and add `audio` back after — Ctrl-C, restart with the
   default lanes. `--seed-audio-from-site` is safe with a lane subset: it
   only fills the audio queue in the state file for later. Running all
   three lanes alongside a batch breaks nothing; both Whisper jobs just
   run slower.
5. **A script run on any other Mac must make zero YouTube requests,
   including the indirect ones.** Rule 1 says "any YouTube script"; the
   easy ones to miss are a CivicClerk, Legistar, CivicPlus, Granicus or
   PrimeGov event whose media is a YouTube embed (the adapter fetches
   captions), WO-144's queue probe (it calls yt-dlp for metadata), and
   WO-134's title check (YouTube's oEmbed). None of them look like a
   YouTube fetch in the calling script. WO-913 (2026-09-20) made about two
   such requests from the wrong Mac through a normal ingest of a
   CivicClerk find (Toledo OR). Any wrapper that resolves, probes or
   ingests off the drip Mac calls `scripts/youtube_fetch_guard.install()`
   before anything else: after that, any lookup of a YouTube hostname
   raises instead of connecting, and `youtube_fetch_guard.REFUSED` lists
   which hosts were refused so the caller can hand that row to the drip
   lane as a lead (`research/youtube_channel_leads.csv`) instead of losing
   it. `scripts/wo912_wo913_ingest_confirmed.py` is the worked example.
   A separate browser process (Playwright) is not covered by the guard;
   a script that drives one must refuse YouTube URLs itself. **This rule
   is YouTube-only.** Vimeo is not blocked the way YouTube is from a
   normal office/residential connection — a script run anywhere else can
   still make Vimeo requests for video/metadata. The one place Vimeo
   *is* blocked today is Render's own service specifically fetching
   Vimeo **captions** (see the "vimeo" lane row above and `BACKLOG.md`'s
   "Vimeo blocks Render" entry) — that's why the vimeo lane exists on
   this Mac at all, not because Vimeo shares rule 5's YouTube concern.

## Start it

From a checkout of rtr-deeplink on `main`, with the repo's `.env` in place:

```bash
caffeinate -i .venv/bin/python scripts/youtube_drip.py --seed-audio-from-site
```

`caffeinate -i` stops the Mac idle-sleeping; keep the lid open or use
clamshell mode with power — a closed lid still sleeps and the drip
crawls at ~1 page an hour. `--seed-audio-from-site` (first start only)
loads every page already marked captions-disabled into the audio lane.

It keeps its memory in `~/.rtr/youtube_drip/`:

| File | What it is |
|---|---|
| `drip.log` | every page, every block, timestamped |
| `state.json` | what is done, what is queued, current block; survives restarts — now also holds the vimeo lane's own `vimeo_done`/`vimeo_blocked_until`/`vimeo_block_level` keys, kept entirely separate from the YouTube-family ones, and (WO-1997) `vimeo_audio_queue`/`vimeo_audio_done` for the Vimeo Whisper lane; a `vimeo_done` value of `robots_disallowed` or `needs_audio` says where that video went. WO-2035 adds `vimeo_next_turn_at`, `vimeo_audio_last_start_at`, `vimeo_audio_held` and `vimeo_audio_dropped` (see below); WO-2045 replaces WO-2035's `vimeo_headless_challenge_streak` with `vimeo_challenge_days`, `vimeo_headless_passed` and `vimeo_fresh_challenges` |
| `daily_status.csv` | one line per day: captions ingested / marked / failed, fed ok / skipped / needing identity review, dead videos, audio done / failed, blocks, and (WO-1147) vimeo ingested / marked / failed / blocks in their own columns — a Vimeo challenge bumps `vimeo_blocks`, never the shared `blocks` column |
| `fed_pages.csv` | one row per page the feed lane created, with the government the Archive keyed it to and whether a human should check it |
| `dead_videos.csv` | one row per removed video with the channel's newest streams, for a human to pick a replacement meeting from |
| `vimeo_coverage.json` | Vimeo process only (WO-2035): which governments the Archive already covers, read at most every 12 hours |
| `audio_coverage.json` | YouTube process only (WO-2037): the same list, plus each Archive page's `gov_id`, for the YouTube audio lane; read at most every 12 hours |
| `lock` | stops a second copy starting on this Mac |

Stop it with Ctrl-C; start it again the same way. It resumes.

## Once a day

```bash
.venv/bin/python scripts/youtube_drip.py advance
```

(No `git pull` first since WO-2047: the drips keep the worktree on `main`,
rule 3.) `advance` edits the queue file in the worktree, which the
self-update counts as a local edit: it raises the ALERT and waits until the
local copy matches main's. Once the advance PR has merged, run
`git checkout -- scripts/tier3_auto_transcription_queue.txt` in the drip
worktree and the next hourly update goes through.

`advance` removes the queue lines the feed lane has already handled,
tells the Archive the new remaining count, and folds the feed lane's
probe rows (piled up locally all day — see below) into the tracked
`scripts/tier3_auto_transcription_queue_probe.csv`. Commit **both**
files (`git add scripts/tier3_auto_transcription_queue.txt
scripts/tier3_auto_transcription_queue_probe.csv`) on a branch and open
a PR titled "Advance tier 3 auto-transcription queue (YouTube drip)" —
the same thing the GitHub feed does for the other platforms. If the PR
conflicts, take the union of both sides' lines (see
`docs/COVERAGE_HANDOVER.md` §5.6 for the one exception — a deliberately
*deleted* line stays deleted).

**WO-1997:** `advance` also folds the Vimeo process's local
`scripts/vimeo_robots_disallowed_queue.local.txt` into the tracked
`scripts/vimeo_robots_disallowed_queue.txt`. When it prints a fold
count, add that file to the same commit.

**WO-248 (2026-09-12):** the feed lane's probe rows used to go straight
to the tracked CSV above, live, all day — every one of those writes made
the working tree dirty hours before this once-a-day commit, and `main`
kept growing the same file through merged sweeps in the meantime, so
`git pull` conflicted on it every single day (append-only, nothing was
ever lost, but it took a hand-resolved union each time). They now go to
a local, gitignored buffer instead
(`scripts/tier3_auto_transcription_queue_probe.local.csv`), and `advance`
folds that buffer into the tracked file once, right here, then empties
it. **After this lands, `git pull` on this Mac once more; every pull
after that is clean.**

**WO-1016 (2026-09-23), extended WO-1176 (2026-10-03): the queue file's line format.** A line is
`URL`, `URL<TAB>SOURCE_URL`, or, as of this WO, `URL<TAB>SOURCE_URL
<TAB>GOV_ID` (SOURCE_URL may be blank when only GOV_ID is known:
`URL\t\tGOV_ID`). `app.platforms.queue_probe.parse_queue_line()` is the
one place this shape is parsed — `scripts/feed_tier3_auto_
transcription.py`'s `_parse_queue_line()` and this script's own three
call sites of that name all delegate to it.

**WO-1176 (2026-10-03) added three optional columns:** `URL<TAB>SOURCE_URL
<TAB>GOV_ID<TAB>TITLE<TAB>DATE<TAB>MEETING_BODY` (DATE is `YYYY-MM-DD`; a
bad date is read as blank, with a warning). They exist for a bare file
link (Google Drive, a `.mp4`, Dropbox), whose resolver returns no title,
date or body. The resolver's own value wins; the queue line only fills a
blank. A still-untitled page gets its meeting body plus " meeting" as a
title. `queue_probe.parse_queue_entry()` is the one parser (it returns a
`QueueLine`); `parse_queue_line()` still returns the first three columns.
`queue_probe.append_queue_line()` takes `title=`, `date=`, `meeting_body=`.
The drip's feed lanes pass the new columns through. Note
`tier3_long_meetings_deferred.txt` uses columns 4-6 for jurisdiction,
duration and title instead, so never move a deferred line into the queue
by hand; use `append_queue_line()`. Writers that know a
government emit the 3rd field since 2026-09-23
(`queue_probe.EMIT_GOV_ID_IN_QUEUE_LINES = True`), flipped only after
this Mac confirmed it runs the tolerant readers.

**This Mac runs the drip from its own worktree, not its main checkout:
`~/rtr-deeplink-drip-worktree`, branch `drip-local` (confirmed
2026-09-23).** Pulling `main` in the main checkout does not update the
drip. Since WO-2047 the drips update that worktree and restart themselves
(rule 3); by hand, bring that worktree to the current `main` commit, then
restart the drip. On 2026-09-23 it was 136 commits behind,
and Ctrl-C (SIGINT) did not stop the drip; SIGTERM did. No diagnosis yet
— note it if it happens again.

## Backfill sweeps (occasional, not part of the drip loop)

`scripts/backfill_archived_pages.py --platform youtube --missing-channel-only`
(WO-295) also needs to run on this Mac, but it is a separate, one-off
script, not part of the three lanes above. It re-resolves archived
YouTube pages whose `video_channel` is still NULL (~1,676 as of
2026-09-12, after `scripts/backfill_video_channel.py` — see below —
filled the rest for free), one real YouTube call per page, paced by its
own `--delay`. It shares this Mac's one YouTube budget with the drip
(Rule 1 above), so stop the drip (Ctrl-C) or drop to
`--lanes captions,feed` first — the same accommodation Rule 4 describes
for a manual Whisper run.

Run `scripts/backfill_video_channel.py --apply` first, from the
Archive's Render shell (not this Mac — it makes no YouTube call and is a
plain DB write, so it belongs where every other DB-only backfill runs,
per CLAUDE.md). That fills most of the NULL rows from per-video records
already in the repo, so the drip-Mac sweep below only touches the
genuine remainder instead of all ~3,464 affected pages.

```bash
# dry run first, on a small slice
.venv/bin/python scripts/backfill_archived_pages.py --platform youtube --missing-channel-only --dry-run --limit 20
# the real run
.venv/bin/python scripts/backfill_archived_pages.py --platform youtube --missing-channel-only --delay 3
```

## Identity: what the drip does not do

The drip never decides which government a video belongs to, never
writes a pin, never judges whether a video is a real meeting, and never
picks a replacement for a dead one. The Archive keys each fed page with whatever pins are
deployed; pages it could not key with evidence are listed with
`needs_review=yes` in `~/.rtr/youtube_drip/fed_pages.csv`. Someone
reviews that file and writes pins — how, in
`docs/YOUTUBE_DRIP_IDENTITY_REVIEW.md`.

## What healthy looks like

`daily_status.csv` shows 200–400 captions or feed actions a day, a few
blocks or none, and no day with zero actions while there was work.

## Why is a lane yellow or red? (WO-2001)

Run `scripts/drip_diagnose.py` after `scripts/drip_dashboard_snapshot.py`.
It reads the snapshot in `~/.rtr/dashboard/`, each drip's `drip.log`,
`state.json` and `leads_queue.csv`, and the tier-3 queue on the local
`origin/main` ref. It makes no network request and changes no drip file.

It checks each yellow or red lane, each gray lane with meetings waiting,
each queue over 200 whose lane is not green, and the snapshot's own
reconciliation. It looks for: a drip not running or gone quiet; blocks, and
whether one item caused most of them; repeat tries on the same item; idle
hours while work waited (host deferrals, the Render gate); and gaps in the
dashboard itself.

Each finding has a kind: `reporting` (the dashboard is wrong), `one-off`
(one item or state cleanup), `long-term` (a code change), or `decision`
(needs Ryan). It writes `diagnosis.json` next to the snapshot and prints a
short report. A finding marked `auto_fixable` is safe to apply by hand
(back up `state.json` first); the tool never applies it.

The same WO changed the snapshot in two ways. The Render workers lane is
graded in audio chunks against 1,788 a day (the best day measured,
2026-12-11; a floor, not a limit), and shows gray "Starved" when its queue
holds under a day of work. Pages on `/internal/transcript-wanted` (YouTube
and Vimeo) are counted in the lane that reads that list, even while they
rest after failed tries.

## A stuck turn restarts the drip (WO-2061)

On 2026-12-28 the YouTube drip's turn after 01:45 never finished. The
process was alive and idle, but it logged nothing for 6.4 hours, until a
person restarted it at 08:10. The cause was not found: the main thread sat
in the event loop, awaiting something that never returned.

Now a watchdog thread checks every minute. If one turn has run for more
than 90 minutes (`TURN_STALL_LIMIT_SECONDS`) and no Whisper job is
running, it writes an alert ("a turn has run N min without finishing") and
restarts the drip with the same flags, the way the self-update does. State
is saved after every turn, so the drip resumes from the last finished one.
It never restarts during a Whisper job. It is off for `--once` and
`--dry-run`.

If `alerts.log` shows this alert often, look for the lane named in it: a
lookup there is hanging.

## One bad item never holds the drip (WO-1175)

A lane that raises on the same item twice, or is blocked on it three times,
pushes that item to the back of its queue: it is skipped for 4 hours, then
8, 16 and so on up to 48. The other lanes keep their turns in the meantime.
Each push-back writes one line to `~/.rtr/youtube_drip/alerts.log`, logs an
`!!! DRIP ALERT` at ERROR level and raises a macOS notification. A failure
before any item is picked skips that lane; the drip pauses for 5 minutes
only when no other lane had work (WO-1990). The strike counts live in `state.json`
(`strikes`, `deferred_until`); a success clears an item's strikes.

The drip also puts its `drip.log` handler back if a library removes it. The
audio lane's import of `transcribe_backlog_locally.py` does exactly that
(`logging.basicConfig(force=True)`); on 2026-10-03 it left the drip working
but silent for 11 hours. That event now raises an alert too.

**Start it with its output captured**, not sent to `/dev/null`:
`... youtube_drip.py --lanes ... > ~/.rtr/youtube_drip/stdout.log 2>&1`.

**An audio job has a time limit (WO-1188).** One Whisper job in the `audio`
lane may run at most 4 hours (`AUDIO_JOB_TIMEOUT_SECONDS`). Past that, the
drip gives up waiting, strikes the page out (pushed back 4 hours, then
longer) and moves on to the next lane. The Whisper thread itself cannot be
killed from the drip, so it may still finish in the background and use the
CPU; the page stays in the queue. After 3 such failures (WO-2005,
`AUDIO_MAX_STRIKES`) the page is recorded in `audio_done` as `failed` and
never tried again, so it cannot keep using download slots. A job that
raised counts the same way, and its strikes clear only when a job ends with
a result (WO-2026; before that, the next pick wiped them). A page is picked
at most once a day (`audio_picked_today`), in both audio lanes, so one page
never takes two of the day's slots. A page Whisper already tried (anything
in `audio_done`) is never queued again.

**`audio_done` values.** `ingested`, `skipped` and `failed` are Whisper
results. `dropped-covered` (WO-2037, `AUDIO_DROPPED_COVERED`) is not: the
page was dropped before any download because its government is already
covered (next section). Every requeue skips it like any other value. The
dashboard leaves it out of "YouTube pages stuck" and out of "already tried
by Whisper", and the diagnosis reports it on its own line: "N dropped
because the government is already covered".

**One page per government, none for a covered one, in the YouTube audio
lane too (WO-2037).** Ryan's rule (see the Vimeo section below) now applies
to the YouTube audio queue in code, with WO-2035's own helper
(`fetch_covered_gov_pages()`) and its definition of "good". It is checked
when the captions lane hands a page over, after the start-up requeue, and
before each pick:

- a page whose government has another page with a good transcript leaves
  the queue: `audio_done` = `dropped-covered`, `audio DROPPED` in the log;
- only one page per government stays in `audio_queue`; the others wait in
  `audio_held` (`audio HELD`) and go back to the queue once that one ends
  (`audio QUEUED`), or are dropped if it was ingested;
- the government is the Archive's `gov_id` for the page, not the queue
  entry's: on 2026-12-17 only 19 of 102 entries carried one (WO-2036). The
  drip reads it from the same export list (a second walk, of pages with no
  transcript);
- a page with no `gov_id`, or an `rtr:unknown:<host>` one, is never dropped
  or held;
- a reader's request is not checked: a reader asked for that meeting, so a
  dropped page they request is still downloaded;
- it calls only the Archive, never YouTube. If the Archive does not answer
  and there is no earlier list, the backlog waits (reader requests still
  run).

**Reader requests come first in the audio lane (WO-1969).** When a reader
presses "Request Transcript from Audio" on a YouTube meeting, the site only
records it. The audio lane reads the open requests from the Archive
(`GET /internal/youtube-audio-requests`, at most every 15 minutes) and takes
them oldest first, before the backlog. Since WO-2091 (Ryan, 2026-12-31) they
may use every download of the day; before that it was one a day. The daily
total did not change, and the backlog gets what is left. The page tells the reader
no date. A reader who leaves an email hears from the Archive when the
transcript lands (WO-2093); this Mac sends no email. `drip.log` marks these jobs `audio-req`. If the Archive does not
answer that list, the lane logs a warning and works the backlog as before.

**Reader requests for Vimeo meetings (WO-2091).** The same button on a Vimeo
meeting is recorded too (`GET /internal/youtube-audio-requests?kind=vimeo`).
The `vimeo` lane takes a requested page first. If its captions were already
tried and there were none, the page goes to the front of the `vimeo-audio`
queue. A requested page is not dropped because its government is covered, and
not held because another page of that government is queued. The pace (one
Vimeo gate) is unchanged, and Whisper still gets each page once.

## The Vimeo Whisper lane (WO-2035)

Ryan, 2026-12-17: "remove the cap and just make the rate limit one attempt
every 5 minutes". The lane had a daily cap. On 2026-12-17 it spent all 6
slots between 00:12 and 00:44, then sat idle with 21 meetings queued.

**Pace: one Vimeo gate.** Both Vimeo lanes (`vimeo` captions and
`vimeo-audio`) wait on the same gate. A turn starts at least 5 minutes
after the previous Vimeo turn started (`--vimeo-audio-gap-seconds`,
default 300), whatever its outcome. A turn that made more Vimeo requests
waits longer: 100 seconds per request from the turn's start
(`VIMEO_SECONDS_PER_REQUEST`). The usual Whisper turn makes 3 page
requests (oEmbed, the plain player page, the headless render), which
comes to the same 5 minutes. The media download itself happens inside
the job, and only one job runs at a time. The gate is in `state.json`
(`vimeo_next_turn_at`), so a restart keeps it. There is no daily cap;
`--vimeo-audio-per-day` still sets one if you want it.

**A Vimeo refusal is a block, not a failed page.** The drip backs off on
the Vimeo ladder (15 minutes, then 30, 1 hour, 2, 4) when:

- the media download gets HTTP 401, 403 or 429;
- any Vimeo request gets HTTP 429;
- the headless browser is challenged on a video it got through before
  (`vimeo_headless_passed` in `state.json` holds those video ids);
- the headless browser is challenged on 3 videos in a row that were never
  challenged before, all within one hour.

A page caught in one of these keeps its place and gets no strike. The
plain player page answering 401 is not a signal at all: it does that on
nearly every page, also when the headless render works. Before WO-2035, a
challenge on 2026-12-17 04:14 and 04:20 was recorded as two pages failed
for good.

**Any other headless challenge counts against that video only (WO-2045).**
Vimeo challenges some videos every time and lets others through every
time, at the same pacing. Of 52 videos tried from 2026-12-14 to 12-19, 31
always got through, 18 were always challenged and 3 were mixed. WO-2035
treated 2 challenged pages in a row as a Vimeo block, so once the queue
held mostly always-challenged videos the lane slept for good. Now, in both
Vimeo lanes:

- the day goes on the page (`vimeo_challenge_days` in `state.json`), and
  its Whisper try waits at least 24 hours;
- it is not one of the page's 3 Whisper tries;
- challenged on 3 different days, the page is set aside for good
  (`vimeo_audio_done` says `challenged`; log line `vimeo-audio SET-ASIDE`);
- the lane goes on to the next page after the usual gap, not a block.

The log line for a single challenge is `vimeo-audio CHALLENGED <slug> --
... (challenged on 1 of 3 days; next try after <time>)`. The dashboard
counts set-aside pages in the Vimeo audio queue row's
`set_aside_challenged` field.

**No probe of the player page.** Vimeo's media URL only comes from the
headless render. Without it, the Whisper script used to run ffprobe on the
player page (an HTML page), twice; that can never work. It now stops
there (`VIMEO_NO_MEDIA_URL_REASON` in `transcribe_backlog_locally.py`).

**Retry limits.** A page stays with the Whisper lane until its result is
final, and is never handed back to the captions lane:

| Result | What happens |
|---|---|
| Ingested | done |
| Whisper found no speech in any chunk ("no usable segments") | failed for good after this one try: the audio is silent |
| Any other failure (ffprobe, no media URL, a timeout, a raised job) | a strike; tried again after a day; failed for good after 3 |
| A Vimeo refusal (above) | no strike; the drip backs off |
| The headless browser challenged on this video (WO-2045) | no strike; tried again after a day; set aside for good after 3 different days |

On every start the drip removes from the Whisper queue any page Whisper
already finished, and marks it done for the captions lane, so the
`/internal/transcript-wanted` list cannot send it round again. A `drip.log`
line, `vimeo-audio start: ...`, gives the counts.

**One page per government, none for a covered one.** Ryan: "we only need
one meeting per gov and only govs that aren't already in the archive with
at least one meeting". Before a page is queued or picked for Whisper, the
drip checks its `gov_id` against the Archive: if another page of that
government has a good transcript, the page is dropped
(`vimeo_audio_dropped`, `vimeo-audio DROPPED` in the log). "Good" is the
Archive's own rule (`_has_good_transcript()`: real content, no garbled,
hallucination, sparse or truncation warning). Only one page per government
stays queued; the others wait in `vimeo_audio_held` until that one ends.
A page with no `gov_id`, or an `rtr:unknown:<host>` placeholder, names no
government (`COVERAGE_HANDOVER.md`), so it is never dropped or held. The
coverage list is read from `GET /internal/export/pages?has_transcript=true`
at most every 12 hours. If the Archive does not answer and there is no
earlier list, the lane waits rather than spend a download.

**Log lines.** `vimeo-audio START` (a job starts, with its try number),
`INGESTED`, `FAILED` (with "try n of 3"), `REFUSED`, `DROPPED`, `HELD`,
`QUEUED`. The dashboard grades the lane on how much of the time it could
work it spent running a job or waiting out the gap after a start.

**The feed lane skips Vimeo queue lines when the `vimeo` lane is off (WO-1961).** Fed Vimeo pages can only get captions from the `vimeo` lane, so without it the feed lane leaves those queue lines alone instead of creating pages that sit waiting. Add `vimeo` to `--lanes` and the feed lane takes them again.

**Depth governments skip the caption read and the covered rule (WO-2089,
Ryan 2026-12-30).** A `gov_id` listed in `depth_gov_ids.txt` in the Vimeo
drip's state directory (`~/.rtr/vimeo_drip/`, one per line, `#` comments
allowed; read on every turn, so no restart is needed) is taken in depth:

- the Vimeo lane does not read its captions (Ryan: "assume the vimeo page
  will human check and skip straight to vimeo audio"), so no Vimeo request
  is made for it there; it goes to the Whisper queue marked `whisper_only`,
  and the log says `GATED ... depth government, captions not tried`;
- the Vimeo Whisper lane never drops its pages as "covered";
- its pages still go to Whisper one at a time (held behind each other), and
  each page still gets Whisper once.

Every other government keeps the covered rule above. The file is local to
the drip Mac and is not in the repo.

## When to tell Ryan

- Any new line in `alerts.log` that you cannot explain.

- A block that lasts more than 24 hours (the log shows repeated
  `BLOCK ... sleeping 240 min` with nothing between).
- The audio lane blocked twice in one week — YouTube's tolerance for
  downloads is still being measured, and that number is the measurement.
- `tick failed (12 in a row)` or higher — an hour of the same error is
  no longer a blip. The log line above it names the error.
- `another youtube_drip is already running` when you know it isn't:
  delete `~/.rtr/youtube_drip/lock` only after `pgrep -f youtube_drip`
  shows nothing.

## Options

```
--lanes captions,feed,audio,leads          run a subset (vimeo and direct are separate processes, see above)
--spacing-seconds 180                      gap between turns (do not lower); the same for all three processes
--audio-per-day 3                          audio downloads per day
--vimeo-audio-gap-seconds 300              Vimeo process: at least this long between Vimeo turns (WO-2035)
--vimeo-audio-per-day N                    Vimeo process: an optional daily cap on Vimeo Whisper jobs (default: none)
--direct-low-water 10                      direct lane: feed while fewer than this many non-YouTube/non-Vimeo pages are waiting
--model-size small                         Whisper model for the audio lane (default: sized from RAM)
--dry-run                                  do everything except write to the site
--once                                     one step, then exit (for a quick check)
--no-self-update                           WO-2047: no hourly fetch, no worktree update, no restart on new code (on by default; off with --once and --dry-run)
```

## Leads lane: when a government is passed (WO-2063)

A government is passed when the Archive has a page under its `gov_id` with a
meeting under 2 years old. The lane reads that from the Archive (at start,
every 12 hours, and after each page it adds), not from its own verdicts:

- `passed_govs` in `leads_progress.json` is rewritten on every lead. Editing
  it has no effect. `done_urls` still says which leads were tried.
- A refused, failed, old or misfiled pick leaves the government open, so its
  next lead is tried. A lead already in `done_urls` is not tried again; take
  its address out of `done_urls` (drip stopped) to retry it.
- While a pick waits in the leads buffer or the queue, that government's
  other leads wait.
- If the Archive's list was never read and the Archive does not answer, the
  lane waits; the log says so and it tries again after 15 minutes.

Each row of `leads_results.jsonl` has `add_result`: the add's own answer,
"waiting in the queue", "already waiting", "already tried" or "not a single
video". A `pass` there means the pick was good, not that a page exists.

`needs-human` now also covers a pick that may be another government's; the
reason says why (`scripts/youtube_leads_owner.py`).

## Titles lane: title and channel lookups (WO-2085)

To look up titles and channels for a list of videos, write one video id or
YouTube link per line to `~/.rtr/youtube_drip/titles_queue.txt`. No
restart is needed.

- The lane runs in the YouTube process whenever `leads` (or `titles`) is in
  `--lanes`. It takes a gate turn before leads, which only fill the turns
  left over, and does nothing while the queue file is empty.
- Each turn looks up one video, metadata only: no captions, no page,
  nothing queued.
- Results go to `~/.rtr/youtube_drip/titles_results.csv`: `video_id`,
  `title`, `upload_date`, `channel`, `channel_url`, `error`, `checked_at`. A
  video already in the results is not looked up again.
- A block signature is a block, the same as in any other lane: the drip
  pauses, and the video stays in the queue.
- Never run a lookup script beside the drip. On 2026-12-29 one at 1 every
  3 minutes, running beside the gate, met a bot check at its 68th video.

## Leads lane: reading a lead again (WO-2066)

`scripts/youtube_leads_retry.csv` lists leads to read once more. It is in the
repo, so the drip Mac gets it with its own hourly update; `done_urls` needs no
edit and the drip need not stop.

- `gov_id` and `lead_url` name a lead in `leads_queue.csv`. `read_url` is the
  address to read this time. A lead no longer in the queue file is left out.
- Retries come after every new lead. A government the Archive covers, or with
  a pick waiting, is passed over, so a second line of the same government is
  used only when the first gave no page.
- A retry ignores a video whose title is dated over 2 years ago and a video
  already tried. A video refused as `[NO-OWNER]`, or that failed because the
  site was down (`ingest failed (5xx)`), may be tried again.
- Finished lines are in `done_retries` in `leads_progress.json`, as
  `gov_id|read_url`. Results are in `leads_results.jsonl` with `"retry": true`.
- To read a lead again, add a line with a `read_url` not listed for that
  government yet.
- A lead with no `government` is judged by the registry's name for its `gov_id`
  (WO-2076).
- A lead address with a Google redirect tail (`/videos&sa=D&source=docs&usg=...`)
  is read without the tail (WO-2087, `clean_lead_url()`). With the tail, the
  Woodland JUSD lead was read as a block 12 times (2026-12-17 to 12-29).
- A school channel may use its place name plus "USD", "ISD", "Schools" and the
  like (WO-2078, `channel_uses_short_school_name()`).

## Leads lane: where the identity guard reads (WO-1178)

The leads lane's "linked from the government's own site" credit refuses
addresses seen for governments in two or more states. It reads, once per run:

- the research leads file: `$RTR_LEADS_CSV` if set, else
  `~/Documents/rtr-business/research/youtube_channel_leads.csv`;
- every `reports/drip_handoff_*/leads.csv` in this checkout.

If the research file is missing (the drip Mac has no `rtr-business` repo), the
handoff files alone are used. The log has one line, "leads guard source: ...",
saying which. Set `RTR_LEADS_CSV` only if you keep a copy of the research file.
