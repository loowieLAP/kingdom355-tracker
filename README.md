# Server 355 tracker

Hourly and daily tracking of server 355 alliances from the Last Asylum Tracker API, with a dashboard published by GitHub Pages.

## What it collects
- **Every hour** (1 request per alliance): each alliance's member list. Comparing it with the previous hour gives joins and leaves, might change over 24 h, kills, honour, tech, activity points, and **contributions** (a member's honour or tech went up that hour). From these come the per-player activity columns and the alliance activity-by-hour table.
- **Once a day** at `daily_hour_utc` (1 request per player): every player's squads, saved as a dated snapshot in `data/daily/` so each player's history builds up.
- Never stored: map coordinates, shields and online flags that the API also returns.

## Outputs (on the dashboard's Downloads tab)
`players.csv`, `kvk.csv` (players with confirmed activity in the last 24 h), `squads.csv`, `alliances.csv`, `activity.csv`, `changes.csv`.

## Request budget
| Mode | Per day |
|---|---|
| Test mode (now): 4 alliances hourly + 4 squad lookups | about 100 |
| All 35 alliances hourly | about 840 |
| Daily squads for every player (about 2,800) | about 2,800 |
| **Full** | **about 3,650** |

Full mode needs about 4 keys of 1,000. List them in `config/alliances.json` → `keys` with the requests each must keep free (`reserve`), and add each as a repository secret (`LAT_KEY_1` … `LAT_KEY_4`). A key is used until it reaches its reserve, then the next one takes over. If all keys run out, the remaining squad lookups wait for the next day; the strongest players are looked up first. No requests are spent on quota checks: each answer from the tracker reports what is left.

## Going live
In `config/alliances.json` set `"test_mode": false`. Everything in `alliances` is then polled hourly and every player gets a daily squad lookup.

## Setup
1. **Settings → Secrets and variables → Actions**: secret `LAT_KEY_1` = your tracker key.
2. **Settings → Actions → General → Workflow permissions**: **Read and write permissions**.
3. **Settings → Pages → Source**: **GitHub Actions**.
4. **Actions → Hourly tracker → Run workflow** (tick "Also look up squads now" for a first full run).

State between runs (latest member lists, 7-day history) is kept in the workflow cache, not in git, so the repository stays small. If the cache is ever lost, activity history restarts but the daily snapshots in `data/daily/` remain.
