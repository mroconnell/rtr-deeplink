# Drip handoff 2026-12-28_moved-pages-2-checked-2026-12-28_d7c33e: 8 leads from rtr-findmeeting run moved_pages_2_checked_2026-12-28

These come from the Find Meeting run `moved_pages_2_checked_2026-12-28` (rtr-findmeeting `apply`). For each government below, the run found YouTube or Vimeo
links on the government's own website. No YouTube request was made.

Every government here was checked first: no Archive page under 2 years old, and the address is not already on the drip list
(rtr-business `research/youtube_channel_leads.csv`), in the queue or in the queue history. Template addresses and addresses seen in
two or more states were left out. The same rows were added to the rtr-business drip list with `verified=false`.

## The file

`leads.csv`, one row per address. Same columns as the earlier handoffs.

| Lane | Kind | Count of 8 |
|---|---|---|
| youtube | channel | 8 |

## Why each lead was suggested (8 of 8 have the page's own words)

What the government's own page said around the link (`found_context` in `leads.csv`). Rows from runs before 2026-10-05 have none.

| Government | Address | Found on the page |
|---|---|---|
| Granville County, NC (us:county:37077) | https://www.youtube.com/@granvillecounty9206/streams | found on https://www.granvillecounty.org/302/Board-of-County-Commissioners |
| Flemington borough, NJ (us:place:3423700) | https://www.youtube.com/channel/UC5YRuQjROfoiB0EORD1JhVw | found on https://historicflemington.com/: "Youtube Channel"; page "Flemington, NJ - Home"; nearby: "Newsletter SDL Portal Schools Seniors Parking Permits Traffic Alerts Trash & Recycling Youtube Channel Water Service Alerts" |
| Lawndale city, CA (us:place:0640886) | https://www.youtube.com/@lawndalecitytv7478 | found on https://lawndale.ca.gov/government/city_council/city_council_meetings |
| Gulf County, FL (us:county:12045) | https://www.youtube.com/@GulfCoBOCC/streams | found on https://www.gulfcounty-fl.gov/: "Watch Gulf Co Commission Mtgs" under heading "Gulf County, Florida"; page "Home - Gulf County, FL"; nearby: "Watch Gulf Co Commission Mtgs"; grade: strong (Jev: regular_meeting 0.83) |
| Renfrew, ON (ca:csd:3547048) | https://www.youtube.com/@townofrenfrew-councilpage1657 | found on https://www.renfrew.ca/: "Town Council YouTube Page" under heading "Town Hall"; page "Homepage / Renfrew"; nearby: "Town Council YouTube Page"; grade: unknown (Jev: cannot_tell 0.86) |
| Sparks city, NV (us:place:3268400) | https://www.youtube.com/@cityofsparks/playlists | found on https://www.sparksnv.gov/: "YouTube Playlists" under heading "Main Menu"; page "Sparks, NV"; nearby: "My Sparks App Social Media Terms and Conditions Sparks News YouTube Playlists"; grade: unknown (Jev: cannot_tell 0.97) |
| Sparks city, NV (us:place:3268400) | https://www.youtube.com/@cityofsparksmeetings/streams | found on https://www.sparksnv.gov/government/city_clerk/public_meetings_agendas.php |
| Manatee County, FL (us:county:12081) | http://www.youtube.com/user/ManateeCountyFla | found on https://www.mymanatee.org/: "Youtube Logo" under heading "Engage"; page "Home"; grade: unknown (Jev: cannot_tell 0.75) |

## The pass

Verify every row skeptically: add it only if the channel or video shows clear meetings of this government's board or school district body. Columbus City Schools OH is the good example: an explainer video, on a channel that also carries the board's meetings.

1. Check that the channel or video is the government's own public body, not a school, a county, a tourism office or a person.
2. Check for meeting videos of that body.
3. Verify through the drip's normal `leads` lane. Record "no channel" or "no meetings" as findings with a reason.
4. A row whose note says "do not walk channel": file the single video only; never walk its channel.

Push results to this branch under this folder. Don't merge; the coordinator folds them into the rtr-business drip list.

## Four more, added by hand

The run's screen held these because nothing on the page names the video. Ryan asked on 2026-12-28 for every tier 2 find to be queued. They are the last four rows of `leads.csv`, so the file has 12 rows, not 8. Add a page only when the title names the government.

| Government | Lane | Address |
|---|---|---|
| Shelby village, MI (us:place:2672840) | youtube | https://www.youtube.com/@villageofshelby218 |
| South Newton township, PA (us:cousub:4204172384) | youtube | https://www.youtube.com/watch?v=5Ga8ufeqADE |
| Alton city, MO (us:place:2900964) | youtube | https://www.youtube.com/watch?v=KhMPgXi3mGM |
| Ouray County, CO (us:county:08091) | vimeo | https://vimeo.com/1252507753 |
