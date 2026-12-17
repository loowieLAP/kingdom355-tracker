# Kingdom 355 tracker

Daily snapshots of Last Asylum alliances from the Last Asylum Tracker API, kept in this repository, with a small dashboard (`index.html`) published by GitHub Pages.

## How it works
- `.github/workflows/daily.yml` runs every day at 04:15 UTC (and on demand from the **Actions** tab → **Daily snapshot** → **Run workflow**).
- `scripts/fetch.py` reads `config/alliances.json`, fetches each alliance and its players, and saves `data/snapshots/YYYY-MM-DD/<server>_<TAG>.json`. `data/index.json` lists every day.
- The workflow commits the new files, so the full history stays in git.
- API keys are repository secrets (`LAT_KEY_1`, `LAT_KEY_2`, `LAT_KEY_3`). They are never written to a file or a log.

## Test mode (now)
`max_players_per_alliance` is `1`: only each alliance's strongest player is fetched. That is 2 requests per alliance, about 8 a day for the 4 alliances.

To go live, set it to `null` (every member, about 100 requests per alliance) and add the other alliances to the list.

## Sharing the load between keys
List each key in `config/alliances.json` → `keys`, with the requests it must keep free (`reserve`). Each alliance goes to the first key with enough quota left. Add the matching secret in **Settings → Secrets and variables → Actions**, and a line for it in the workflow's `env:` block if it is beyond `LAT_KEY_3`.

`LAT_KEY_1` keeps 450 requests free so the DNC page's own morning sync still has its quota.

## Setup
1. Create the repository on GitHub (public, so the free plan can publish the dashboard) and upload these files.
2. **Settings → Secrets and variables → Actions → New repository secret**: name `LAT_KEY_1`, value your tracker key.
3. **Settings → Actions → General → Workflow permissions**: choose **Read and write permissions**.
4. **Settings → Pages**: Source **Deploy from a branch**, branch `main`, folder `/ (root)`.
5. **Actions → Daily snapshot → Run workflow** to test it once.
