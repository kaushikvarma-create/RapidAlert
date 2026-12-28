# Fixed values and hard-wired links: analysis of 28 December 2026

Every constant, address, port and import in `backend/` was listed by script, and `frontend/`, `scripts/` and the launchers were searched for addresses, ports and names. This page says what may change at a site without touching code, what still cannot, and what is fixed on purpose.

## Made dynamic with this change

| What | Before | Now |
|---|---|---|
| Recorder time | the Thor's address was typed into each recorder; the port was a constant | devices come from the camera list, the address from the routing table, the port from the settings; a change of any of them is carried to the recorders |
| Wired and Wi-Fi port | the names of this Thor's ports were in the code; `network.ethernet_interface` and `network.wifi_interface` in the settings did nothing | the settings decide; if that port does not exist, the one with a link is taken |
| Hotspot address | always shown as the usual one | the one the hotspot really has |
| Dashboard link in fault mails | `localhost:7000`, which is the reader's own device | this machine's address and the port in the settings |

## Already dynamic

Cameras, prompts, scanner limits, tickets, WhatsApp, clips, retention, model servers, thresholds, concurrency and mail recipients are settings. Logins are in `.env`. The ticket sender, locations, scanner and time sync are modules that can be changed or replaced on their own.

## Solved on the product branch, not yet in the live code

Site name, sender address, default mail recipients and hotspot names; the mail server in one place instead of two; one owner for the ticket sending.

## Still fixed

| What | Where | Matters when |
|---|---|---|
| Ports of the live view (8554, 8888, 8889, 9997, 1935) | `mediamtx_service.py`, `main.py`, `frontend/app.js` | another program on the machine uses one of them |
| Time zone label "IST" | mails, reports, watchdog, dashboard | a site outside India |
| Report hours (every 6 h from 06:00) | `reporting_service.py` | a site with other shifts |
| Mail server (Gmail) | `watchdog_emailer.py`, `reporting_service.py` | a customer with a mail server of their own |
| Default dashboard port 7000 | several files, and `stop.sh` always frees 7000 | the port is changed in the settings |
| Heat warning limit | `blackbox.py` and `diagnostics.py`, once each | one is changed and the other forgotten |
| Addresses of the internet check | three files | a network that blocks them |

## Links between parts

The import rules (`tests/architecture`) list 27 imports that cross a boundary. Most are in three files: `main.py` (all routes in one file), `scheduler.py` (calls six services directly) and `watchdog.py`. New ones are refused by the tests, so the number can only fall. The split is planned on the product branch.

## Fixed on purpose

Scene thresholds, concurrency and queue limits (calibrated on site), protocol numbers, size and time limits that protect the machine, and the login lock-out rules.
