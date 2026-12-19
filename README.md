# Server 355 tracker

**Site: [dnc355](https://loowielap.github.io/kingdom355-tracker/)**, with Server monitoring and Player history refreshed every hour, plus CSV downloads.

Tracks server 355 alliances from the Last Asylum Tracker API with **one key of 1,000 requests a day, using at most 800 of them**, and publishes:
- a dashboard on GitHub Pages;
- dated daily snapshots in `data/daily/`;
- the files the [DNC] page reads, on the `latest` branch.

This project is the only thing that calls the tracker. The DNC page's morning sync reads its data from here and spends no requests.

## Where the daily requests go (800 of 1,000)

Every call costs 1 request: one alliance member list, or one player's squads. The quota resets at **00:00 UTC** (01:00 Paris). No requests are spent on quota checks, because each answer reports what is left.

The project never takes the key below **200 left** (each key's `reserve`), so it spends at most 800 a day. Those 200 stay free for anything else, such as the DNC page's fallback if GitHub is down for a day.

| What | How it's counted | Requests a day | Share of 1,000 |
|---|---|---:|---:|
| **Tier A member lists**: DNC, PHX, WAR, NOVA, every hour | 4 alliances × 24 runs | **96** | 10% |
| **Tier B member lists**: the next 6 alliances by power (so our top 10), every 2 hours | 6 × 12 runs | **72** | 7% |
| **Tier C member lists**: the other ~25 alliances of 355, once a day (keeps the top-10 ranking right) | 25 × 1 | **25** | 3% |
| **KvK enemy member lists**: up to 10 alliances set on the DNC page, every 2 hours | 10 × 12 runs | **120** | 12% |
| **DNC squads**: every DNC player, once a day (around 05:07 Paris) | ~99 players | **~99** | 10% |
| **AD / Elixir opponent**: member list + every player's squads, once a day | 1 + ~70 players per opponent | **~71** each | 7% each |
| **Rolling squad refresh**: our top 10 and the KvK enemy's, oldest reading first | whatever is left | **~300** | 30% |
| **Safety margin**: never spent | `squads.safety_margin` | **10** | 1% |
| **Kept free**: never touched by this project | each key's `reserve` | **200** | 20% |
| **Total** | | **1,000** | |

This was checked by simulating three days of hourly runs against a fake API with a 10-alliance KvK enemy. Every day spent exactly 790: 193 member lists of ours, 120 KvK enemy member lists, 98 DNC squads, 91 opponent, 288 rolling.

**More keys:** the schedule adapts to how many key secrets are set (`every_hours`, `count`, `max` and `daily_top_per_side` can be lists `[1 key, 2 keys, 3 keys, 4+ keys]`):

| | 1 key | 3 keys | 4 keys |
|---|---|---|---|
| Our alliances followed closely | top 10 (4 hourly + 6 every 2 h) | top 20, all hourly | **top 20, all hourly** |
| KvK enemy followed closely | 10 strongest, every 2 h | 10 strongest, hourly | **20 strongest, hourly** |
| Rest of 355 and the other enemy tags | once a day | once a day | **every 6 hours** |
| Daily squad reading, strongest first | 150 a side | 150 a side | **250 a side** |

With 4 keys (3,200 a day), our top 20 and a 40-tag KvK enemy list (20 followed closely):

| Per day | Requests |
|---|---:|
| Our member lists (top 20 hourly + the other ~15 every 6 h) | 540 |
| KvK enemy top 20, hourly | 480 |
| Other enemy alliances (~20), every 6 h | 80 |
| DNC squads + AD opponent | 189 |
| Squads: each side's 250 strongest daily (500), then the rotation | **~1,900** |
| **Total** | **3,190** (800 per key, 10 kept as margin) |

With 4 keys, the rolling pool (our top 20 + the enemy top 20, about 3,200 players without DNC) is read about **every 2 days**, and the 500 strongest every day. Outside KvK (no enemy set) it's **every day** for the whole top 20. During KvK, `rolling_only` can put all squads on the enemy's alliances plus our top 10, so they're read daily.

**The KvK enemy:** the tracker can't list another server's alliances, so editors type up to 40 of the enemy's tags on the DNC page. Every one is read once a day (every 6 hours with 4 keys) and ranked by might, and the 10 strongest (20 with 4 keys) are followed closely. Nobody needs to work out the top 10.

Each player is read at most once a day. **KvK priority:** each side's 150 strongest players by might (250 with 4 keys; `squads.daily_top_per_side`) are read first every day, so the top of both sides is always fresh and comparable. Once everyone in the close tiers has been read, spare lookups go to the rest (`squads.spill_over`). Every squad lookup also returns the player's might history, which gives their 7-day might growth at no extra cost.

Without a KvK enemy set, that rest of the server gets its squads read too, rotating over a few days.

Without a KvK enemy set, those 120 requests also go to the rolling refresh. Before KvK, `rolling_only` can put the whole rolling budget on chosen alliances.

### How each run decides what to spend
Runs happen every hour at :07 UTC.
1. **Member lists:** poll every alliance that is due for its tier.
2. **Daily pass:** in the first run at or after `daily_hour_utc` (04:00 UTC), look up DNC squads, fetch the opponents and save the day's snapshot. If GitHub skips that run, the next run does it. A newly set opponent is fetched at the next run, without waiting for the daily pass.
3. **Rolling squads:** the run computes its share of what's left:
   - start from the requests left today;
   - take off the member-list polls still to come today, the safety margin, and the daily pass if it hasn't run yet;
   - divide by the runs left before 00:00 UTC.

   So early runs never starve later polls, and the last run of the day spends whatever is left.

Each run's spending, broken down by purpose, is in `site/data/meta.json` and `latest/server.json` → `run.spent` and `run.spent_today`.

### Tuning (`config/alliances.json`)
| Setting | Effect on requests |
|---|---|
| `tiers.A.alliances` | each alliance added: **+24** a day (taken from the rolling refresh) |
| `tiers.B.count` | each alliance moved from C to B: **+11** a day |
| `tiers.*.every_hours` | a number, or a list by number of keys `[1 key, 2 keys, 3 keys, 4+ keys]` (also for `tiers.B.count`, `tiers.K.max` and `squads.daily_top_per_side`); e.g. tier B every 3 hours instead of 2: **−24** a day; KvK every 6 hours instead of 2: **−80** a day |
| `tiers.K.max`, `tiers.K.max_tags` | how many KvK enemy alliances are followed closely (10, or 20 with 4 keys), and how many tags are accepted (40) |
| `squads.rolling_tiers` | whose squads the rolling refresh reads: `["A","B","K"]`; add `"C"` for the whole server (about 1,400 more players) |
| `squads.rolling_only` | e.g. `["PHX","WAR"]` before KvK: the whole rolling budget goes to those alliances (about 490 squads a day, so each player daily) |
| `squads.opponents_daily: false` | **+71** a day per opponent for the rolling refresh |
| `squads.safety_margin` | requests left unspent each day |
| `keys[].reserve` | 200 = the project uses at most 800 a day; 0 = it uses all 1,000 (rolling refresh about every 6 days) |
| `test_mode: true` | about 100 a day: tier A only, 1 squad lookup per alliance, no opponents, no rolling refresh |

## Keys and who owns them
| Owner | Repository secret | Kept free for the owner | Used by this project |
|---|---|---:|---:|
| Loowie | `LAT_KEY_LOOWIE` | 200 | up to 800 a day, first |
| Reaper | `LAT_KEY_REAPER` | 200 | up to 800 a day, after Loowie's |
| Shiro | `LAT_KEY_SHIRO` | 200 | up to 800 a day, after Reaper's |
| Arch | `LAT_KEY_ARCH` | 200 | up to 800 a day, after Shiro's |

Keys are used in that order. A key whose secret isn't set is skipped. The values live only in GitHub secrets, never in this repository. Each extra key adds its requests to the rolling squad refresh: with three keys (up to 2,400 a day), everyone's squads are refreshed about every 1–2 days. To add someone, add an entry under `keys` in `config/alliances.json` and a secret `LAT_KEY_<NAME>`, and add that name to the `env` list in `.github/workflows/tracker.yml`. Each run's spending by key owner is in `run.spent_by_key`.

## What it collects
- **Member lists:** joins and leaves, might, kills, honour, tech and activity points. From these come **contributions** (a member's honour or tech went up since the last poll) and the activity-by-hour table. Tier B and C alliances are polled less often, so their contributions are placed within a 2- or 6-hour window.
- **Squads:** each player's squad mights, with the date they were read.
- **Never stored:** map coordinates, shields and online flags that the API also returns.

## Outputs
- **The dnc355 site** (GitHub Pages, rebuilt every run): `index.html` is built from the DNC page's public view, so it has every read-only page (home dashboard, caravan, notices, calendar, members, Elixir, server monitoring with a switch between our server and the KvK enemy's, KvK comparison with who-can-take-whom and the enemy watchlist, player history, settings). DNC-internal pages stay on the R4 page only: DNC progress, recruiting, the KvK log and the Alliance Duel / Elixir opponents. `sw.js` lets the site open offline from the home screen plus an About page with the refresh schedule and the CSVs below. It reads:
  - `tracker.json`: DNC player data (`latest/dnc.json`), hourly;
  - `k355/`: a copy of `latest/`, for the server charts;
  - `data.json`: what editors type on the DNC page, from the `pagedata` branch. The DNC page's hourly refresh replaces that branch whenever something changed (players' comments are left out).
- **Downloads:** `players.csv`, `kvk.csv` (players with confirmed activity in 24 h), `squads.csv`, `alliances.csv`, `activity.csv`, `changes.csv`.
- **`data/daily/YYYY-MM-DD.json.gz`:** one snapshot a day of every tracked player (alliance, level, might, kills, squads and their reading time, contributions in 24 h, activity points), committed to `main`.
- **`latest` branch** (replaced every run, so it adds nothing to the history):

  | File | Contents |
  |---|---|
  | `dnc.json` | DNC players in the page's own format |
  | `opp_ad.json`, `opp_elixirA.json`, `opp_elixirB.json` | opponents in the same format |
  | `server.json` | per-alliance daily series, the current table, activity by hour, recent joins and leaves |
  | `players.json` | search index: name, alliance, might, level, squad 1, strongest squad, 7-day might gain, kills, all squads, kills gained and strongest-squad change over up to 7 days, 7-day activity, and for enemy players only the time of their last detected activity |
  | `hist/00.json` … `hist/15.json` | every player's daily history, split by player id |

## Imported history
`data/daily/2026-12-16.json.gz` and `data/import/changes-2026-12-16.csv` come from the server-355-intel export of 17 Dec. The 16 Dec might is computed as might on 17 Dec minus its 24-hour change, with levels and alliances as of 17 Dec, so the charts start on 16 Dec.

`data/import/last-active-360-2026-12-18.json` comes from the "Server comparison - Players" sheet of 18 Dec (server 360, 2,388 players in 35 alliances). It gives each enemy player's last detected activity until the tracker's own hourly readings take over. The same sheet showed 20 enemy alliances the tracker didn't follow yet, AFP (3.1B, 7th strongest) among them; they were added to the KvK list.

## Opponents and KvK enemy
`config/opponents.json` is written each morning by the DNC page's sync, from the page's Opponents tab:
- `ad`, `elixirA`, `elixirB`: `{server, tag}`, fetched once a day with squads.
- `kvk`: `{server, tags: [...]}`, up to 40 tags. All are read once a day; the 10 strongest by might are polled every hour (every 2 hours with 1 key) and their players join the rolling squad refresh. They appear on the Server monitoring page as `SERVER:TAG`.

The tracker can't list another server's alliances (its map endpoints are Pro-only), so editors type the enemy's tags on the page. It can also be edited here by hand.

## Setup
1. **Settings → Secrets and variables → Actions**: add the secrets `LAT_KEY_LOOWIE`, `LAT_KEY_REAPER`, `LAT_KEY_SHIRO` and `LAT_KEY_ARCH`, each with that person's tracker key.
2. **Settings → Actions → General → Workflow permissions**: choose **Read and write permissions**.
3. **Settings → Pages → Source**: choose **GitHub Actions**.
4. **Actions → Hourly tracker → Run workflow**, and tick "Run the daily pass now" for a first full run.

**State between runs** (latest member lists, 7-day activity, squad readings) is kept in the workflow cache, not in git, so the repository stays small. If the cache is lost, the activity history and squad readings start again, but the daily snapshots in `data/daily/` remain.
