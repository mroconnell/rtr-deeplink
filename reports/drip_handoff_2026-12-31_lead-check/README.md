# Drip handoff: YouTube lead check, 2026-12-31

23 addresses for 18 governments with no meeting under 2 years old in the Archive (checked live 2026-12-31). No YouTube request was made to prepare this list.

| Group | Addresses | How to run it |
|---|---|---|
| 1. Checked by Ryan (North Shore NY, Cleveland TX) | 2 | Look up title and date, then feed |
| 2. Channels and playlists (`lane` = youtube) | 11 | Leads lane |
| 3. Single videos (`lane` = titles) | 10 | Titles lane only |

**Group 1.** Ryan opened both videos on 2026-12-31. Each has its own filing rule in this change.

- Wait for the Archive deploy that includes this change.
- Look up the title and date first, in the titles lane.
- If the meeting is under 2 years old, feed it by its id and `gov_id`, with the title and date.
- If it is older, do not feed it. Report the newest full meeting on the playlist (North Shore) or channel (Cleveland). That video needs its own filing rule first.

**Group 2.** Add these to `leads_queue.csv`. Keep the owner check on. Some may belong to another body: `@jimhtr` (Amador CA), `@smcnews2671` (Schreiber ON), `@highstreetmediaproductions4226` (Northeastern York PA) and `@wBUC` (Oswego NY) do not name the government.

**Group 3.** Put the ids in `titles_queue.txt`. Do not add a page. The titles and owners get checked first.

**Pace and order.** Normal pace, inside the gate. Run groups 2 and 3 after the WO-2066 re-read. Skip a government that has gained a recent page in the meantime.

**Not in this list.** The same Find Meeting run found about 740 more YouTube links. For almost all of these governments the drip has already read the channel in the last months, and the re-read used its retry too, with no recent meeting found.

Results, please: `results.csv` in this folder (`gov_id`, `address`, `what_happened`, `page_address`).
