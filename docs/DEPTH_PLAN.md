# Depth plan: more meetings for governments we already cover

Written 2026-12-30. Ryan set the direction. This page says what the plan
is and which machine does each part. Change it here when the plan changes,
so every machine reads the same thing.

## The plan

- **Goal.** Add more meetings for governments the site already has, so more
  people find them through AI chat, search and shared links.
- **Where.** Start with the Bay Area. Oakland and other large cities,
  counties and transit agencies go deepest.
- **Which meetings.** Favor recent meetings of the main governing body, such
  as the city council. Go deeper where readers show interest.
- **Pace.** Add slowly. Be polite to government sites, and keep costs and
  the database small. Do not add every new meeting automatically.

## The three kinds of meeting

| Tier | What it means | How it gets added |
|---|---|---|
| 1 | The recording already has captions we can read | Granicus meetings: a fixed, approved list on Ryan's Mac |
| 2 | The recording is on YouTube | The drip Mac only |
| 3 | No captions, so we transcribe it | The shared queue, then Render or local Whisper |

## Who does what

**Ryan's Mac**

1. It adds the approved Granicus meetings one at a time, up to 7 a day,
   through January 28, 2027. Nobody adds to that list without Ryan's OK.
2. It never makes a YouTube request.

**GitHub**

1. `scripts/tier3_auto_transcription_queue.txt` is the shared tier 3 queue.
   Anyone adding tier 3 meetings adds lines there, in a pull request, with
   `append_queue_line()` in `app/platforms/queue_probe.py`. No separate
   scheduler is needed.
2. The "Feed tier 3 auto-transcription queue" job takes lines from the
   front and makes a page for each. It does not transcribe.

**Render**

1. The worker transcribes pages with no transcript, oldest first. It
   finished about 30 a day in the last week of December 2026.

**The drip Mac (Ol McClaude)**

1. It makes every YouTube request, at its normal pace and through its
   normal gate. See `docs/YOUTUBE_DRIP_RUNBOOK.md`.
2. It adds a steady number of Bay Area YouTube meetings each day. Ryan has
   not set the number yet.
3. It picks more meetings when its own list runs low, starting with the two
   lists below. It judges for itself when it is running low and which
   meetings to pick.
4. It transcribes tier 3 pages with local Whisper, one at a time, newest
   first. See the next section.

It has no part in the Granicus job, and it does not pick tier 3 meetings.

## Local Whisper on the drip Mac

Running since 09:50 on 2026-12-30, as reported by Ol McClaude.

- **What it does.** `scripts/transcribe_backlog_locally.py --newest-first`
  takes pages that are already on the site and have no transcript. It does
  not take lines from the queue file.
- **Why newest first.** Render works from the oldest end, so the two rarely
  pick the same meeting. If they do, the ingest step does not store an
  identical transcript twice.
- **YouTube is blocked in this run.** The plain command would fetch YouTube
  audio outside the drip's gate. Ol McClaude runs it with a block on YouTube
  addresses. **Do not run the plain command without that block.** The
  YouTube audio lane handles those pages.
- **Where it runs.** `~/rtr-deeplink-drip-worktree`, which updates itself
  from `main` every hour.
- **Speed.** A local batch on December 9 transcribed 89 of 100 meetings. A
  typical meeting took about 7 minutes and the longest took 48. At that pace
  the roughly 123 non-YouTube pages waiting on December 30 would take about
  15 to 25 hours.
- **Label.** Transcripts are stored as AI transcripts.

## Picking more YouTube meetings

For both lists:

- Use single-video links with no `list=` part, so one link never becomes a
  whole playlist.
- Send the `gov_id` each time.
- Skip meetings the Archive already has.
- Use the feed lane, not the leads lane. The leads lane skips a government
  that has a page from the last two years, and most of these do.

### Saved links

These 31 came from the governments' own pages or meeting lists on December
28 and 29. Nobody has opened the videos.

| Government | gov_id | Meeting date | Video |
|---|---|---|---|
| Menlo Park | `us:place:0646870` | 2026-12-08 | https://www.youtube.com/watch?v=J2lPkoiq0aI |
| Menlo Park | `us:place:0646870` | 2026-12-01 | https://www.youtube.com/watch?v=bywpP09a14I |
| Menlo Park | `us:place:0646870` | 2026-11-17 | https://www.youtube.com/watch?v=_0PJCKH23k8 |
| Menlo Park | `us:place:0646870` | 2026-11-10 | https://www.youtube.com/watch?v=w1lNOndx8Y0 |
| Menlo Park | `us:place:0646870` | 2026-10-27 | https://www.youtube.com/watch?v=btJc38oC5KE |
| Menlo Park | `us:place:0646870` | 2026-10-13 | https://www.youtube.com/watch?v=lID4uJU1klw |
| Cloverdale | `us:place:0614190` | 2026-11-11 | https://www.youtube.com/watch?v=MioTR5C5QNY |
| Cloverdale | `us:place:0614190` | 2026-11-04 | https://www.youtube.com/watch?v=mIWd8L0sC6g |
| Cloverdale | `us:place:0614190` | 2026-10-28 | https://www.youtube.com/watch?v=J6Rv--P0onc |
| Cloverdale | `us:place:0614190` | 2026-10-21 | https://www.youtube.com/watch?v=LAnuhuaKf_M |
| Cloverdale | `us:place:0614190` | 2026-10-14 | https://www.youtube.com/watch?v=h22Hgt48dbA |
| Cloverdale | `us:place:0614190` | 2026-10-07 | https://www.youtube.com/watch?v=gCO3qmHMe4A |
| Cotati | `us:place:0616560` | 2026-11-24 | https://www.youtube.com/watch?v=r193tFxqCSY |
| Cotati | `us:place:0616560` | 2026-11-10 | https://www.youtube.com/watch?v=gc4udsBK37A |
| Cotati | `us:place:0616560` | 2026-10-27 | https://www.youtube.com/watch?v=Ec6IVizRVMU |
| Cotati | `us:place:0616560` | 2026-10-13 | https://www.youtube.com/watch?v=IEacuE6X84A |
| Ross | `us:place:0662980` | 2026-11-18 | https://www.youtube.com/watch?v=1B-M_G2gA5g |
| Ross | `us:place:0662980` | 2026-11-12 | https://www.youtube.com/watch?v=xWOILImHKDw |
| Ross | `us:place:0662980` | 2026-10-13 | https://www.youtube.com/watch?v=0MuBcTgNgYE |
| Ross | `us:place:0662980` | 2026-10-08 | https://www.youtube.com/watch?v=Cc2rp5e-DHI |
| Millbrae | `us:place:0647486` | 2026-11-10 | https://www.youtube.com/watch?v=drhbEl4pqLE |
| Millbrae | `us:place:0647486` | 2026-10-27 | https://www.youtube.com/watch?v=XjT_j2GVbgM |
| Millbrae | `us:place:0647486` | 2026-10-13 | https://www.youtube.com/watch?v=u6IhCFD3rGo |
| Golden Gate Bridge District | `rtr:us:ca:golden-gate-bridge-highway-and-transportation-district` | 2026-11-20 | https://www.youtube.com/watch?v=kxCrEtX5j5Q |
| Golden Gate Bridge District | `rtr:us:ca:golden-gate-bridge-highway-and-transportation-district` | 2026-10-23 | https://www.youtube.com/watch?v=RfnNMRPL044 |
| Los Altos | `us:place:0643280` | 2026-10-27 | https://www.youtube.com/watch?v=y_se4bfFyOk |
| Los Altos | `us:place:0643280` | 2026-10-13 | https://www.youtube.com/watch?v=lk2NX0_MElM |
| Los Gatos | `us:place:0644112` | 2026-12-15 | https://www.youtube.com/watch?v=9VmkjEl8KD8 |
| Hillsborough | `us:place:0633798` | 2026-12-14 | https://www.youtube.com/watch?v=hfGP5GtN7jI |
| Woodside | `us:place:0686440` | 2026-10-27 | https://www.youtube.com/watch?v=TjV8_VHKy_U |
| Colma | `us:place:0614736` | 2026-10-14 | https://www.youtube.com/watch?v=tf5p_aOwxyc |

### Channels to look at next

Confirm that a channel belongs to the government before using it.

| Government | gov_id | Channel |
|---|---|---|
| Albany | `us:place:0600674` | https://www.youtube.com/channel/UCaqt7VUKAE0HZdNVYca09ag |
| Atherton | `us:place:0603092` | https://www.youtube.com/channel/UCuzZUPvUYlPx0XDIl3AiMmg |
| Calistoga | `us:place:0609892` | https://www.youtube.com/channel/UCTpbms5e05CzcxouiSdLsCA |
| Corte Madera | `us:place:0616462` | https://www.youtube.com/channel/UCXRfUh7kV_4mHVgpEWCRIXw |
| Larkspur | `us:place:0640438` | https://www.youtube.com/channel/UCn93I9hPfvEivHnwDo32XbA |
| Monte Sereno | `us:place:0648956` | https://www.youtube.com/channel/UCHAKtZUxiXDavBbFBIEz3iA |
| Moraga | `us:place:0649187` | https://www.youtube.com/channel/UCHM6g1KpmQgqy0hi-gUjZbA |
| Newark | `us:place:0650916` | https://www.youtube.com/channel/UC383NGSxaPwZP1lkJbo2T8A |
| Palo Alto | `us:place:0655282` | https://www.youtube.com/channel/UC-j1sS-c6up6UvSzDNOHhHw |
| Portola Valley | `us:place:0658380` | https://www.youtube.com/channel/UC73wsQ9KpnKFFrFYqjsFPPQ |
| San Bruno | `us:place:0665028` | https://www.youtube.com/channel/UC27qOw-HC10jUkZuOVJb3vA |
| San Carlos | `us:place:0665070` | https://www.youtube.com/channel/UCauL-xGBGU3foDIXDY6VHKQ |
| San Mateo | `us:place:0668252` | https://www.youtube.com/channel/UCtQV2ZVAgoV6smi6kWfQU8A |
| Sonoma | `us:place:0672646` | https://www.youtube.com/channel/UChZjUrg2rNLYxTgQHhFy-Tg |

Palo Alto: our notes say Midpen Media posts the city's meetings at
https://www.youtube.com/user/TheMediaCenter5, not on the channel above.
Midpen may carry other governments too, so use only videos that are clearly
Palo Alto's.

## Not decided yet

- How many YouTube meetings the drip Mac adds each day.
- Who adds the next tier 3 batch, and when. Transcription is the slow step,
  so a good time is when most of the last batch has transcripts.

## Record so far

| Batch | Result on 2026-12-30 |
|---|---|
| 10 Bay Area YouTube meetings | 10 pages with captions (`reports/drip_handoff_2026-12-29_bay_area_day1/`) |
| 84 Bay Area council meetings for tier 3 | 31 pages made, 53 still in the queue |
