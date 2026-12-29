# Drip handoff 2026-12-28_lead-check-2026-12-28_e70c02: 5 leads from rtr-findmeeting run lead_check_2026-12-28

These come from the Find Meeting run `lead_check_2026-12-28` (rtr-findmeeting `apply`). For each government below, the run found YouTube or Vimeo
links on the government's own website. No YouTube request was made.

Every government here was checked first: no Archive page under 2 years old, and the address is not already on the drip list
(rtr-business `research/youtube_channel_leads.csv`), in the queue or in the queue history. Template addresses and addresses seen in
two or more states were left out. The same rows were added to the rtr-business drip list with `verified=false`.

## The file

`leads.csv`, one row per address. Same columns as the earlier handoffs.

| Lane | Kind | Count of 5 |
|---|---|---|
| youtube | channel | 3 |
| youtube | playlist | 2 |

## Low-confidence rows (1): verify skeptically

The handle names another body. Add a row only if the channel or video shows clear meetings of this government's board or school district body. `leads.csv` has no note column, so the doubt is written here (and in the drip-list note).

| Government | Address | Note |
|---|---|---|
| Canton village, NY (us:place:3612331) | https://www.youtube.com/@cantonvillagetownyoutube9253 | rtr-findmeeting run lead_check_2026-12-28 (2026-12-28): 179 YouTube address(es) linked from the government's own site; YouTube not fetched; NOT hand-read; low confidence: handle names Canton town, New York; suggested for Canton village, NY; address also on the list under Canton town, New York (us:cousub:3608912342); drip: verify skeptically: add only if the channel or video shows clear meetings of this government's board or school district body; found on https://cantonny.gov/: "social icon"; page "Canton, NY"; nearby: "° F Select Language ​ ▼ Translate English Afrikaans Albanian Arabic Armenian Azerbaijani Basque Belarusian Bengali Bosnian Bulgarian Catalan Cebuano Chinese (Simplified) Chinese (Traditional) Croatian" |

## Shared with a neighbouring body (1)

Ryan (2026-10-03): fine to give each neighbouring body the row.

| Government | Address | Note |
|---|---|---|
| Hyde Park village, VT (us:place:5034975) | https://www.youtube.com/watch?v=IbIYC5HthPQ&list=PLT7pk1tW-pwuiS1vyXLKsuXxYlB0HM6st&index=5 | rtr-findmeeting run lead_check_2026-12-28 (2026-12-28): its meeting source has no video; 9 YouTube address(es) linked from the government's own site; YouTube not fetched; NOT hand-read; shared with neighbouring body Hyde Park town (us:cousub:5001535050, also in Lamoille County); found on https://hydeparkvt.com/boardscommissions/selectboard/agendas_and_minutes.php |

## Why each lead was suggested (5 of 5 have the page's own words)

What the government's own page said around the link (`found_context` in `leads.csv`). Rows from runs before 2026-10-05 have none.

| Government | Address | Found on the page |
|---|---|---|
| Douglas School District 51-1, SD (us:sd:4619410) | https://www.youtube.com/@DSDBoxElderSD | found on https://www.dsdk12.net/apps/pages/index.jsp?uREC_ID=358664&type=d&pREC_ID=808097 |
| Ohio City village, OH (us:place:3958002) | https://www.youtube.com/channel/UCKdDEBesjs_aPx3LtZrjKlw | found on https://www.ohiocity.org/: "YouTube" under heading "Connect WITH US"; page "Ohio City" |
| Canton village, NY (us:place:3612331) | https://www.youtube.com/@cantonvillagetownyoutube9253 | found on https://cantonny.gov/: "social icon"; page "Canton, NY"; nearby: "° F Select Language ​ ▼ Translate English Afrikaans Albanian Arabic Armenian Azerbaijani Basque Belarusian Bengali Bosnian Bulgarian Catalan Cebuano Chinese (Simplified) Chinese (Traditional) Croatian" |
| Hyde Park village, VT (us:place:5034975) | https://www.youtube.com/watch?v=IbIYC5HthPQ&list=PLT7pk1tW-pwuiS1vyXLKsuXxYlB0HM6st&index=5 | found on https://hydeparkvt.com/boardscommissions/selectboard/agendas_and_minutes.php |
| James City County Public Schools, VA (us:sd:5100036) | https://www.youtube.com/playlist?list=PLBFMqxZ3V_MwpIDQ1bSQrj1BPtmcRBkS_ | found on https://wjccschools.org/about-wjcc/leadership/school-board/: "visit our YouTube Channel" under heading "How to watch"; page "School Board – WJCC Schools"; nearby: "To watch past School Board meetings, visit our YouTube Channel ." |

## The pass

Verify every row skeptically: add it only if the channel or video shows clear meetings of this government's board or school district body. Columbus City Schools OH is the good example: an explainer video, on a channel that also carries the board's meetings.

1. Check that the channel or video is the government's own public body, not a school, a county, a tourism office or a person.
2. Check for meeting videos of that body.
3. Verify through the drip's normal `leads` lane. Record "no channel" or "no meetings" as findings with a reason.
4. A row whose note says "do not walk channel": file the single video only; never walk its channel.

Push results to this branch under this folder. Don't merge; the coordinator folds them into the rtr-business drip list.
