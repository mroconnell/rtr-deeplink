# Drip handoff 2026-12-24_lost56-checked-2026-12-23_09c73a: 13 leads from rtr-findmeeting run lost56_checked_2026-12-23

These come from the Find Meeting run `lost56_checked_2026-12-23` (rtr-findmeeting `apply`). For each government below, the run found YouTube or Vimeo
links on the government's own website. No YouTube request was made.

Every government here was checked first: no Archive page under 2 years old, and the address is not already on the drip list
(rtr-business `research/youtube_channel_leads.csv`), in the queue or in the queue history. Template addresses and addresses seen in
two or more states were left out. The same rows were added to the rtr-business drip list with `verified=false`.

## The file

`leads.csv`, one row per address. Same columns as the earlier handoffs.

| Lane | Kind | Count of 13 |
|---|---|---|
| youtube | channel | 10 |
| youtube | single_video | 3 |

## Why each lead was suggested (13 of 13 have the page's own words)

What the government's own page said around the link (`found_context` in `leads.csv`). Rows from runs before 2026-10-05 have none.

| Government | Address | Found on the page |
|---|---|---|
| Caldwell County, NC (us:county:37027) | https://www.youtube.com/channel/UCOsX-YDt65IPLOO2t3Qxk7g/videos | found on https://caldwellcountync.org/: "YouTube" under heading "December 2026"; page "Caldwell County, NC / Official Website" |
| Silverton town, CO (us:place:0870580) | http://www.youtube.com/channel/UCmJgal9lUXK5TZahHugprpQ | found on https://townofsilverton.colorado.gov/: "YouTube channel" under heading "Town Meetings"; page "Town of Silverton 2026 / Town of Silverton"; nearby: "Watch Trustee Meetings live or after the fact on the Town's YouTube channel ." |
| Surrey, BC (ca:csd:5915004) | https://www.youtube.com/user/TheCityofSurrey | found on https://www.surrey.ca/: "Follow us on Youtube" under heading "Was this page useful?"; page "Home page / City of Surrey"; nearby: "Follow us on Youtube" |
| Canadice town, NY (us:cousub:3606912100) | https://youtu.be/xXciUGDbtBM | found on https://www.canadiceny.gov/town-supervisor--town-board.html |
| Lambton, QC (ca:csd:2430095) | https://www.youtube.com/watch?v=eCJWe5mf5qk | found on https://www.lambton.ca/fr/vie-municipale/conseil-municipal/seance-du-conseil-proces-verbaux/ |
| Madison County, IN (us:county:18095) | https://www.youtube.com/watch?v=WwxlTbm4lpo | found on https://www.madisoncounty.in.gov/services-and-departments |
| Rhinebeck village, NY (us:place:3661346) | https://www.youtube.com/channel/UCLRgNYRWrQ4OlLD5jX4fqdw/playlists | found on https://villageofrhinebeck.gov/: "YouTube"; page "Village of Rhinebeck"; nearby: "Village of Rhinebeck Home Stay Informed About Rhinebeck Announcements & public notices Calendar: meetings, events & court dates Careers & Opportunities Services & community alerts Contact Boards Mayor" |
| Rockland, MA (us:cousub:2502357775) | https://www.youtube.com/channel/UCv9FVz8gAGocKpCYFspYd9g | found on https://rockland-ma.gov/298/Videos |
| Winchester, CT (us:cousub:0916086440) | https://www.youtube.com/@Winchester_CT | found on https://winchesterct.gov/: "YouTube" under heading "Connect With Us"; page "Winchester, CT / Welcome to our town!"; nearby: "Connect With Us Our Community Town Happenings Links of Interest Attractions & Tourism Places of Worship Job Postings Town & Vision Statement Vital Statistics Flood of 1955 Maps Dial-A-Map" |
| Southington, CT (us:cousub:0911070550) | https://www.youtube.com/@townofsouthington7646 | found on https://www.southingtonct.gov/: "Youtube"; page "Southington, CT"; nearby: "Translate Reset English Afrikaans Albanian Arabic Armenian Azerbaijani Basque Belarusian Bengali Bosnian Bulgarian Catalan Cebuano Chinese (Simplified) Chinese (Traditional) Croatian Czech Danish Dutc" |
| Baker city, LA (us:place:2203985) | https://www.youtube.com/@BakerForward | found on https://cityofbakerla.com/: "Youtube" under heading "Stay in the Know"; page "City of Baker – City of Baker, Louisiana"; nearby: "Facebook-square Twitter Instagram Youtube" |
| Fond du Lac city, WI (us:place:5526275) | https://www.youtube.com/@FDLCityCouncil/featured | found on https://www.fdl.wi.gov/city-council/webcasts/ |
| Waynesville town, NC (us:place:3771500) | https://www.youtube.com/user/TownofWaynesvilleNC | found on https://www.waynesvillenc.gov/: "Connect with us on youtube" under heading "Stay Connected"; page "Home Page / The Town of Waynesville NC"; nearby: "Connect with us on youtube" |

## The pass

Verify every row skeptically: add it only if the channel or video shows clear meetings of this government's board or school district body. Columbus City Schools OH is the good example: an explainer video, on a channel that also carries the board's meetings.

1. Check that the channel or video is the government's own public body, not a school, a county, a tourism office or a person.
2. Check for meeting videos of that body.
3. Verify through the drip's normal `leads` lane. Record "no channel" or "no meetings" as findings with a reason.
4. A row whose note says "do not walk channel": file the single video only; never walk its channel.

Push results to this branch under this folder. Don't merge; the coordinator folds them into the rtr-business drip list.
