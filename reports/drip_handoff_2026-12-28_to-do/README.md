# To-do for the drip Mac, 2026-12-28

Ryan approved both parts on 2026-12-28. No YouTube or Vimeo request was made to build this.

## 1. Load the 46 new leads

The two handoffs below are merged, but the leads lane works from `~/.rtr/youtube_drip/leads_queue.csv`, and nothing in the repo copies a handoff into that file. Please add both.

| File | Leads |
|---|---|
| `reports/drip_handoff_2026-12-28_moved-pages-1-checked-2026-12-28_bba521/leads.csv` | 34 |
| `reports/drip_handoff_2026-12-28_moved-pages-2-checked-2026-12-28_d7c33e/leads.csv` | 12 |

- One of the 46 is Vimeo (Ouray County, CO). It belongs in the Vimeo lane, not `leads_queue.csv`.
- Every address was found on the government's own website. The `run` labels (`moved_pages_*`) are not in `HANDOFF_RUN_PREFIXES`, so please give the rows a source the lane credits, `findmeeting_moved_pages_1_checked_2026-12-28` or `findmeeting_moved_pages_2_checked_2026-12-28`. Those are the labels in the rtr-business list.

## 2. Retry 51 YouTube meetings

`retry.csv` has one row per meeting. In the 2026-12-28 morning export none of the governments the leads named had an Archive page.

| Why it failed before | Count of 51 | Cleared from `fed` first? |
|---|---|---|
| `_ingest() got an unexpected keyword argument 'gov_id'` | 26 | Yes |
| Refused as `[NO-OWNER]` | 21 | No |
| The live stream had not started | 4 | Yes |

- **Send the video link with the row's `gov_id`.** The old queue lines (channel address, no id) would fail again.
- **30 rows need clearing first** (`must_clear_from_fed` = yes). `worth_another_try()` accepts only `[NO-OWNER]`, a 5xx failure and, after #2383, an unknown `gov_id`. These 30 would answer "already tried". Match by video id, since the address in `fed` may be written differently. Stop the drip first, or widen `worth_another_try()`.
- **Clinton, NY is the town, not the village.** The lead said the village. The video is a Town of Clinton meeting and its pin says so. `retry.csv` has the town's id.

## Not asked for

`not_asked.csv` lists 23 more of the 78 that failed: 18 with no proof yet of who owns the video, 4 dead or removed, and Newfane VT, where the video is the town's and the town already has a 2026 page. The other 4 of the 78 went back into the Vimeo queue in #2379.

## Please send back

A `results.csv` in this folder: each row's `gov_id`, address, what happened, and the page address if one was made.
