# Drip handoff 2026-12-09_fix25k-2026-12-09_b092ba: 7 leads from rtr-findmeeting run fix25k_2026-12-09

These come from the Find Meeting run `fix25k_2026-12-09` (rtr-findmeeting `apply`). For each government below, the run found YouTube or Vimeo
links on the government's own website. No YouTube request was made.

Every government here was checked first: no Archive page under 2 years old, and the address is not already on the drip list
(rtr-business `research/youtube_channel_leads.csv`), in the queue or in the queue history. Template addresses and addresses seen in
two or more states were left out. The same rows were added to the rtr-business drip list with `verified=false`.

## The file

`leads.csv`, one row per address. Same columns as the earlier handoffs.

| Lane | Kind | Count of 7 |
|---|---|---|
| youtube | channel | 7 |

## Why each lead was suggested (7 of 7 have the page's own words)

What the government's own page said around the link (`found_context` in `leads.csv`). Rows from runs before 2026-10-05 have none.

| Government | Address | Found on the page |
|---|---|---|
| Elizabethtown city, KY (us:place:2124274) | https://www.youtube.com/@ericlcoe/streams | found on https://www.elizabethtownky.org/government/mayor_city_council/index.php |
| Liberty County, TX (us:county:48291) | https://www.youtube.com/channel/UCb8xervncxOru6q_-aLwxVg | found on https://www.libertycountytx.gov/page/Commissioners.Court |
| Iberia Parish School District, LA (us:sd:2200720) | https://www.youtube.com/@iberiaparishschooldistrict458/streams | found on https://www.iberiaschools.org/126523_2: "Live Streamed Board Meetings" under heading "IPSD School Board"; page "Iberia Parish School District - IPSD School Board"; nearby: "Live Streamed Board Meetings" |
| Flemington-Raritan Regional School District, NJ (us:sd:3405190) | https://www.youtube.com/channel/UC0LHcvRUOS3tjpHN4v-J5wA | found on https://www.frsd.us/: "Visit us on Youtube" under heading "Stay Connected"; page "Home / Flemington-Raritan Regional School District"; nearby: "Contact Us Flemington-Raritan Schools 50 Court Street Flemington, NJ 08822 Phone: (908) 284-7561 Fax: (908) 284-7514 Email Format: firstname.lastname@frsd.us Schools Flemington-Raritan Schools Barley" |
| Riverside Local School District, OH (us:sd:3910014) | https://www.youtube.com/channel/UCbTmn_sGBiEvF2c598hBCSg | found on https://riversidelocalschools.com/: "YouTube"; page "Riverside Local School District"; nearby: "Join our E-Newsletter Employment" |
| Riverside Local School District, OH (us:sd:3910014) | https://www.youtube.com/@riversidelocalschools9003 | found on http://riversidelocalschools.com/BoardCommitteeMeetingsVideo.aspx |
| La Vallée-de-l'Or, QC (ca:cd:2489) | https://www.youtube.com/@mrcdelavallee-de-lor1133 | found on https://mrcvo.qc.ca/: "CONSEIL DES MAIRES" under heading "VENEZ FAIRE CONNAISSANCE"; page "Accueil / MRC de la Vallée-de-l'Or"; nearby: "Suivez nous sur Youtube" |

## The pass

Verify every row skeptically: add it only if the channel or video shows clear meetings of this government's board or school district body. Columbus City Schools OH is the good example: an explainer video, on a channel that also carries the board's meetings.

1. Check that the channel or video is the government's own public body, not a school, a county, a tourism office or a person.
2. Check for meeting videos of that body.
3. Verify through the drip's normal `leads` lane. Record "no channel" or "no meetings" as findings with a reason.
4. A row whose note says "do not walk channel": file the single video only; never walk its channel.

Push results to this branch under this folder. Don't merge; the coordinator folds them into the rtr-business drip list.
