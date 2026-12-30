# Drip handoff: Bay Area day one, 2026-12-29

10 YouTube meetings, one each for 10 Bay Area governments. Ryan approved this batch on 2026-12-29. No YouTube request was made to build it.

- **Queue each video by its link and `gov_id`, the way the 51 retries of 2026-12-28 were queued.** Use the feed lane.
- **Do not load these into the leads lane (`leads_queue.csv`).** That lane skips a government with a page from the last two years, and most of these have one. The point here is to add a newer meeting.
- **Add only these 10 videos.** Each is a single-video link with no playlist. Do not expand to the channel.
- **The owner is already known.** Each link came from the government's own page or meeting list, saved December 28 or 29.
- **Not checked:** whether each video plays or has captions. If one has no captions, the audio lane may drop it because the government is already covered. Please report that row and do not force it.

## Please send back

A `results.csv` in this folder: each row's `gov_id`, address, what happened, and the page address if one was made.
