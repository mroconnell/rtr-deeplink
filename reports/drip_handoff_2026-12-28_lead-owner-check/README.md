# Drip handoff 2026-12-28: owner check on the YouTube leads

These are not new leads. Ryan asked on 2026-12-28 for the lead list to be deduped, after 8 governments turned out to be "covered" only by a neighbour's meeting. No YouTube or Vimeo request was made to build this. There is no `leads.csv` here on purpose, so the shared-address guard does not read these files.

## Why the leads lane needs this

`assess_identity()` (`scripts/youtube_leads_judge.py`) compares the channel's name with the government's name. That does not separate places that share a name: "Town of Victor" contains every word of "Victor village". It also does not look at which government the Archive already files that channel under. The Archive's own refusal (WO-2060) covers only a council meeting sent under a school district's id.

## What to do with each file

| File | Rows | What it is | What is asked |
|---|---|---|---|
| `removed.csv` | 233 | 172 repeats of another row, 37 whose channel or video the Archive files under a different place or body, 24 of YouTube's own pages | Drop any still waiting in `~/.rtr/youtube_drip/leads_queue.csv`. Already dropped from the rtr-business list |
| `holds.csv` | 413 | The address is listed for two or more governments, or the Archive files it under another id (57 rows, `archive_files_it_under`) | Do not add a page from the channel-name match alone. Add only when the meeting's own title names this government and its kind (village, town, city, county, school board). Some are right: a town channel can carry the school board |
| `already_covered.csv` | 3,625 | The government has an Archive page as of the 2026-12-28 09:31 export | Skip those still waiting, unless the newest page is over 2 years old. Check the live export first, since this list ages |
| `status_wanted.csv` | 81 | 63 YouTube and 18 Vimeo meetings the research file called "queued". None is in the queue file or has a page | For each, say what happened: waiting, tried and failed (with the reason), or never seen |

## Also wanted

From `leads_results.jsonl`: every row with verdict `pass` whose `gov_id` and address are in `removed.csv` (why = wrong owner) or `holds.csv`, with the page it made. Those pages may be filed under the wrong government.

Please push the answers to this branch, or a new one, as `results.csv` in this folder. rtr-business will take them from there.

## Suggested code change (not made here)

Before `_add_lead()`, refuse a pass, or send it to `needs-human`, when the Archive already files the channel under another government, or when the channel or title names a different kind of government from the lead's (town against village, county against city).
