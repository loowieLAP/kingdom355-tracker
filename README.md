# Server 355 tracker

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
| **Tier B member lists**: the next 11 alliances by power, every 2 hours | 11 × 12 runs | **132** | 13% |
| **Tier C member lists**: the other 20 alliances, every 6 hours | 20 × 4 runs | **80** | 8% |
| **DNC squads**: every DNC player, once a day (around 05:07 Paris) | ~99 players | **~99** | 10% |
| **Opponent**: member list + every player's squads, once a day | 1 + ~70 players per opponent | **~71** each | 7% each |
| **Rolling squad refresh**: everyone else, oldest reading first | whatever is left | **~312** | 31% |
| **Safety margin**: never spent | `squads.safety_margin` | **10** | 1% |
| **Kept free**: never touched by this project | `keys[].reserve` | **200** | 20% |
| **Total** | | **1,000** | |

This was checked by simulating three days of hourly runs against a fake API. Every day spent exactly 790: 308 member lists, 98 DNC squads, 71 opponent, 313 rolling.

The rolling refresh reads about 310 squads a day. With about 2,800 tracked players, **everyone's squads are refreshed about every 9 days**, the oldest readings first and the strongest players first on ties. With two opponents set (for example Alliance Duel plus an Elixir team), it drops to about 240 a day, about every 12 days. If the same alliance is set twice, it is fetched only once. For a faster cycle, see *Tuning* below: for example, tier B every 3 hours frees 44 a day.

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
| `tiers.B.count` | each alliance moved from C to B: **+8** a day |
| `tiers.*.every_hours` | e.g. tier B every 3 hours instead of 2: **−44** a day |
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

Keys are used in that order. A key whose secret isn't set is skipped. The values live only in GitHub secrets, never in this repository. Each extra key adds its requests to the rolling squad refresh: with three keys (up to 2,400 a day), everyone's squads are refreshed about every 1–2 days. To add someone, add an entry under `keys` in `config/alliances.json` and a secret `LAT_KEY_<NAME>`, and add that name to the `env` list in `.github/workflows/tracker.yml`. Each run's spending by key owner is in `run.spent_by_key`.

## What it collects
- **Member lists:** joins and leaves, might, kills, honour, tech and activity points. From these come **contributions** (a member's honour or tech went up since the last poll) and the activity-by-hour table. Tier B and C alliances are polled less often, so their contributions are placed within a 2- or 6-hour window.
- **Squads:** each player's squad mights, with the date they were read.
- **Never stored:** map coordinates, shields and online flags that the API also returns.

## Outputs
- **Dashboard downloads:** `players.csv`, `kvk.csv` (players with confirmed activity in 24 h), `squads.csv`, `alliances.csv`, `activity.csv`, `changes.csv`.
- **`data/daily/YYYY-MM-DD.json.gz`:** one snapshot a day of every tracked player (alliance, level, might, kills, squads and their reading time, contributions in 24 h, activity points), committed to `main`.
- **`latest` branch** (replaced every run, so it adds nothing to the history):

  | File | Contents |
  |---|---|
  | `dnc.json` | DNC players in the page's own format |
  | `opp_ad.json`, `opp_elixirA.json`, `opp_elixirB.json` | opponents in the same format |
  | `server.json` | per-alliance daily series, the current table, activity by hour, recent joins and leaves |
  | `players.json` | search index |
  | `hist/00.json` … `hist/15.json` | every player's daily history, split by player id |

## Opponents
`config/opponents.json` is written each morning by the DNC page's sync from the page's Opponents tab. It can also be edited here by hand.

## Setup
1. **Settings → Secrets and variables → Actions**: add the secrets `LAT_KEY_LOOWIE`, `LAT_KEY_REAPER` and `LAT_KEY_SHIRO`, each with that person's tracker key.
2. **Settings → Actions → General → Workflow permissions**: choose **Read and write permissions**.
3. **Settings → Pages → Source**: choose **GitHub Actions**.
4. **Actions → Hourly tracker → Run workflow**, and tick "Run the daily pass now" for a first full run.

**State between runs** (latest member lists, 7-day activity, squad readings) is kept in the workflow cache, not in git, so the repository stays small. If the cache is lost, the activity history and squad readings start again, but the daily snapshots in `data/daily/` remain.
