# What works, what does not, what is untested

As of 28 December 2026, version live at the site since 09:50 that day. "Seen working" means observed on the live system or a real device, not only in tests. The test suite has more than 1,660 tests; it runs without cameras, model servers or outside systems.

## Works: seen working live

| Feature | Evidence |
|---|---|
| Video from the recorders | 19 of 24 cameras live; the other 5 are offline at the recorder |
| Scene trigger, routine checks, follow-ups | every live camera had a result within minutes of the last restart |
| Two model servers with a planned restart every 6 days | both healthy; last planned restart 24 December |
| Dashboard and its open routes | every open `GET` route called on 28 December except the endless stream; all answered |
| Reports by mail | sent four times a day; the latest on 28 December, 06:03 |
| Tickets with one picture | 5 real alerts since 24 December, 5 tickets accepted, each at the first try |
| Ticket time | the last two tickets carry the time their picture was taken |
| Second look before a ticket | alerts that were not `HIGH` again raised no ticket |
| Video clips on this machine | cut for `HIGH` and `MEDIUM` alerts, kept 7 days |
| Camera scanner | recorders found, names and channels read |
| Locations from Excel or CSV | the site's list is loaded and matched to cameras |
| Time given to the recorders | all four asked by themselves on 28 December and are right within about 2 seconds |
| Time printed in the pictures | right within 3 seconds on all 19 live cameras |
| One backend at a time, restart by the service | restarts take under 30 seconds |

## Works in tests, not yet seen live

| Feature | What is missing |
|---|---|
| Recorders follow a new address or port of the Thor | reading them works live; the address has not changed yet |
| `time_sync.recorders: "all"` | not used at the site |
| Ticket sent again after the system gave no answer or an error | tested against a stand-in; no real failure since |
| `EXTREME` alerts raise a ticket | none has occurred since the change |
| Live picture of a channel before it is added | tested with a real recorder outside the dashboard; not clicked in the live dashboard while logged in |
| Routes that need the login | tested; on the live system only their refusal without a login was checked |
| Fault mails with the Thor's address in the link | no fault mail since the change |

## Does not work, or not fully

| Problem | Effect | Way around |
|---|---|---|
| Three open routes give out logins (`/api/cameras`, `/api/config`, `/api/network/status`) | anyone on the network can read the camera login and the hotspot password | keep the dashboard on a trusted network |
| Stored pictures by `incident_id` | the first of the five pictures of a motion check is missing | ask by `event_id` |
| "Cameras active" in the watchdog summary and `/api/watchdog/status` | counts cameras that are switched on, also those without video | `cameras_live` in `/api/health/ready` |
| Dashboard and mails show when the model finished | 10 to 25 seconds later than the ticket and the picture | the ticket has the right time |
| Several pictures on one ticket | the ticket system keeps only one file | one picture, or several on one sheet (`pictures` above 1) |
| Every ticket names the same asset (`BimIdentifier`) | the ticket does not say where it is | the camera name is in the title |
| Recorder clocks of other makes than Hikvision | not read and not set | set them on the device |
| Internet away for longer than the retries last | a ticket is tried for 24 hours, a fault mail for about half an hour, a report mail for about 4 minutes; after that a mail is not sent (4 of the last 200 reports, all before 19 December). The recorders get no time once the Thor's own clock counts as unsure | the report stays in the dashboard as a PDF |

## Switched off or on hold

| Feature | State |
|---|---|
| Video on tickets | on hold (`send_video` is false). A GIF plays on their page; MP4 is not confirmed |
| Location name and ID on tickets | on hold; the field names are not agreed |
| WhatsApp alerts | built, switched off; needs an approved template and an access token |
| Export of clips to S3, HTTP or a folder | built, switched off; no destination set |
| Installable package, setup wizard | in work on the product branch |

What can and cannot be set without touching code is in [fixed_values.md](fixed_values.md).
