#!/usr/bin/env python3
"""Server 355 tracker: one run per hour.

Every run   : reads each alliance's member list (1 request per alliance), compares it with the previous hour,
              and records joins/leaves, contributions (honour or tech went up) and other activity (activity points,
              kills or might went up). Coordinates, shields and online flags from the API are never stored.
Daily run   : at daily_hour_utc (or with --daily) it also looks up each player's squads (1 request per player)
              and saves a dated snapshot in data/daily/.
Output      : site/data/*.csv and *.json for the dashboard, rebuilt every run.

State that only the next run needs (latest roster, 7-day history) lives in state/, kept between runs by the
workflow's cache, so it is never committed. API keys come from environment variables named in the config.
"""
import argparse, csv, datetime as dt, gzip, io, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

BASE = "https://api.lastasylumtracker.com/v1"
ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config" / "alliances.json").read_text(encoding="utf-8"))
STATE, SITE, DAILY = ROOT / "state", ROOT / "site" / "data", ROOT / "data" / "daily"
NOW = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
NOW_TS, TODAY = int(NOW.timestamp()), NOW.strftime("%Y-%m-%d")
H, D = 3600, 86400


def utc(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M") if ts else ""


def load(name, default):
    p = STATE / name
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default
    except Exception:
        return default


def save(name, obj):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / name).write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


# ---------- keys and quota: no extra quota calls; each response reports the key's remaining requests ----------
class Keys:
    def __init__(self):
        self.book = load("keys.json", {})
        self.keys = [(k["secret"], int(os.environ.get("RESERVE_OVERRIDE", k.get("reserve", 50))), os.environ.get(k["secret"], "").strip()) for k in CFG["keys"]]
        self.keys = [k for k in self.keys if k[2]]
        if not self.keys:
            sys.exit("No API key: add a repository secret named " + CFG["keys"][0]["secret"])
        self.used = 0

    def left(self, secret):
        b = self.book.get(secret)
        return b["remaining"] if b and b.get("date") == TODAY else None  # None = not known yet today (quota resets 00:00 UTC)

    def pick(self, need):
        for secret, reserve, value in self.keys:
            rem = self.left(secret)
            if rem is None or rem - need >= reserve:
                return secret, value
        return None

    def get(self, path, need=1):
        k = self.pick(need)
        if not k:
            raise QuotaOut()
        secret, value = k
        req = urllib.request.Request(BASE + path, headers={"X-API-Key": value, "User-Agent": "kingdom355-tracker"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = json.load(r)
                break
            except urllib.error.HTTPError as e:
                if e.code in (502, 503, 504) and attempt < 2:
                    time.sleep(5 * (attempt + 1)); continue
                raise
        self.used += 1
        q = (data or {}).get("quota") if isinstance(data, dict) else None
        if q and q.get("remaining") is not None:
            self.book[secret] = {"date": TODAY, "remaining": int(q["remaining"])}
        elif self.left(secret) is not None:
            self.book[secret]["remaining"] -= 1
        return data


class QuotaOut(Exception):
    pass


# ---------- hourly roster pass ----------
def hourly(keys):
    tags = CFG["test_alliances"] if CFG.get("test_mode") else CFG["alliances"]
    roster = load("roster.json", {})          # uid -> latest player row
    hist = load("hist.json", {})              # uid -> {p: [[ts, power]], c: [ts], o: [ts], seen: [ts]}
    allis = load("alliances.json", {})        # tag -> alliance summary
    asamp = load("activity.json", {})         # tag -> [[ts, contributors, members]]
    changes = load("changes.json", [])
    skipped = []
    for tag in tags:
        try:
            a = keys.get(f"/alliances/{CFG['server']}/{urllib.parse.quote(tag)}?fresh=1")
        except QuotaOut:
            skipped.append(tag); continue
        except urllib.error.HTTPError as e:
            skipped.append(f"{tag} (HTTP {e.code})"); continue
        members = a.get("members") or []
        allis[tag] = {"name": a.get("name"), "power": a.get("power"), "members": len(members), "at": NOW_TS, "rank": (a.get("rank") or {}).get("rank")}
        now_uids, contrib = set(), 0
        for m in members:
            uid = str(m.get("uid") or m.get("player_id")); now_uids.add(uid)
            row = {"name": m.get("nick_name") or m.get("name") or "", "tag": tag, "rank": (re.match(r"R[1-5]", m.get("rank_label") or "") or [""])[0],
                   "lv": m.get("lv") or m.get("level"), "power": m.get("power"), "kills": m.get("kills"), "honor": m.get("daily_honor"),
                   "tech": m.get("daily_tech"), "act": m.get("active"), "at": NOW_TS}
            prev, h = roster.get(uid), hist.setdefault(uid, {"p": [], "c": [], "o": [], "seen": []})
            if prev and prev.get("tag") != tag:
                if prev.get("tag"): changes.append([NOW_TS, prev["tag"], "Left", row["name"], prev.get("power")])  # an empty tag means its leave was logged already
                changes.append([NOW_TS, tag, "Joined", row["name"], row["power"]])
            elif not prev and allis_seen(tag, asamp):
                changes.append([NOW_TS, tag, "Joined", row["name"], row["power"]])
            if prev and NOW_TS - prev.get("at", 0) <= 2 * H:
                up = lambda k: (row[k] or 0) > (prev.get(k) or 0) or ((row[k] or 0) < (prev.get(k) or 0) and (row[k] or 0) > 0)
                if up("honor") or up("tech"):
                    h["c"].append(NOW_TS); contrib += 1
                elif up("act") or (row["kills"] or 0) > (prev.get("kills") or 0) or (row["power"] or 0) != (prev.get("power") or 0):
                    h["o"].append(NOW_TS)
            h["seen"].append(NOW_TS); h["p"].append([NOW_TS, row["power"]])
            roster[uid] = {**(prev or {}), **row}
        for uid, r in list(roster.items()):
            if r.get("tag") == tag and uid not in now_uids:
                changes.append([NOW_TS, tag, "Left", r["name"], r.get("power")]); r["tag"] = ""
        if allis_seen(tag, asamp) or members:
            asamp.setdefault(tag, []).append([NOW_TS, contrib, len(members)])
        time.sleep(0.3)
    # trim history: might 26 h, evidence 7 days, alliance samples 7 days, changes 30 days
    for h in hist.values():
        h["p"] = [x for x in h["p"] if NOW_TS - x[0] <= 26 * H]
        for k in ("c", "o", "seen"): h[k] = [t for t in h[k] if NOW_TS - t <= 7 * D]
    for t in asamp: asamp[t] = [x for x in asamp[t] if NOW_TS - x[0] <= 7 * D]
    changes = [c for c in changes if NOW_TS - c[0] <= 30 * D]
    save("roster.json", roster); save("hist.json", hist); save("alliances.json", allis); save("activity.json", asamp); save("changes.json", changes)
    return skipped


def allis_seen(tag, asamp):
    return bool(asamp.get(tag))  # an alliance's first poll lists everyone, which is not a wave of joins


# ---------- daily squad pass ----------
def daily(keys):
    roster, squads = load("roster.json", {}), load("squads.json", {})
    live = [(u, r) for u, r in roster.items() if r.get("tag")]
    if CFG.get("test_mode"):
        n, picked = int(CFG.get("test_players_per_alliance", 1)), []
        for tag in CFG["test_alliances"]:
            picked += sorted([x for x in live if x[1]["tag"] == tag], key=lambda x: x[1].get("power") or 0, reverse=True)[:n]
        live = picked
    else:
        live.sort(key=lambda x: x[1].get("power") or 0, reverse=True)  # strongest first, so a short quota still covers them
    done = 0
    for uid, r in live:
        try:
            p = keys.get("/players/" + uid)
        except QuotaOut:
            break
        except Exception as e:
            print(f"  player {uid}: {e}"); continue
        sq = sorted((s for s in (p.get("squads") or []) if s.get("power") is not None), key=lambda s: s.get("squad") or 0)
        if sq: squads[uid] = {"sq": [s["power"] for s in sq], "at": NOW_TS}
        done += 1; time.sleep(0.25)
    save("squads.json", squads)
    rows = player_rows()
    DAILY.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
        g.write(json.dumps({"date": TODAY, "players": [[r["uid"], r["Player"], r["Alliance"], r["Sanctuary"], r["Might"], r["Kills"], r["Squads"]] for r in rows]}, ensure_ascii=False, separators=(",", ":")).encode())
    (DAILY / f"{TODAY}.json.gz").write_bytes(buf.getvalue())
    days = sorted(p.name[:10] for p in DAILY.glob("*.json.gz"))
    (DAILY / "index.json").write_text(json.dumps(days), encoding="utf-8")
    return done, len(live)


# ---------- outputs ----------
def player_rows():
    roster, hist, squads, short = load("roster.json", {}), load("hist.json", {}), load("squads.json", {}), set(CFG.get("shortlist") or [])
    out = []
    for uid, r in roster.items():
        if not r.get("tag"): continue
        h = hist.get(uid, {"p": [], "c": [], "o": [], "seen": []})
        c24 = [t for t in h["c"] if NOW_TS - t <= D]; o24 = [t for t in h["o"] if NOW_TS - t <= D]
        span = (NOW_TS - min(h["seen"])) if h["seen"] else 0
        old = [x for x in h["p"] if NOW_TS - x[0] >= 23 * H] or h["p"][:1]
        cmp_ts, cmp_pw = (old[-1] if old else (None, None))
        sq = (squads.get(uid) or {}).get("sq") or []
        act24 = "Confirmed" if c24 else "Other evidence" if o24 else "No detection" if span >= 3 * H else "Unknown"
        if span < 23 * H and not c24: cls = "Insufficient history"
        elif len(c24) >= 5: cls = "Highly active"
        elif c24: cls = "Active - contribution"
        elif o24: cls = "Active - other evidence"
        else: cls = "Inactive"
        out.append({"uid": uid, "Player": r["name"], "Alliance": r["tag"], "Rank": r.get("rank", ""), "Sanctuary": r.get("lv"), "Might": r.get("power"),
                    "Squad 1": sq[0] if len(sq) > 0 else "", "Squad 2": sq[1] if len(sq) > 1 else "", "Best squad": max(sq) if sq else "", "Squads": sq,
                    "Kills": r.get("kills"), "Δ might": (r.get("power") or 0) - cmp_pw if cmp_pw is not None and cmp_ts != NOW_TS else "",
                    "Checks 24h": len(c24), "Activity 24h": act24, "Last contribution UTC": utc(max(h["c"])) if h["c"] else "", "Classification": cls,
                    "Honour": r.get("honor"), "Tech": r.get("tech"), "Activity points": r.get("act"),
                    "7d evidence": "Confirmed" if h["c"] else "Other evidence" if h["o"] else "No detection",
                    "Observed hours 7d": len({utc(t)[11:13] for t in h["c"]}), "Comparison UTC": utc(cmp_ts) if cmp_ts and cmp_ts != NOW_TS else "",
                    "Squads UTC": utc((squads.get(uid) or {}).get("at")), "Roster UTC": utc(r.get("at")), "Shortlist": "Yes" if r["name"] in short else "No",
                    "Contribution hours (UTC)": " ".join(sorted({utc(t)[11:13] for t in c24}))})
    out.sort(key=lambda x: x["Might"] or 0, reverse=True)
    return out


CSV_COLS = ["Player", "Alliance", "Rank", "Sanctuary", "Might", "Squad 1", "Squad 2", "Best squad", "Kills", "Δ might", "Checks 24h", "Activity 24h", "Last contribution UTC",
            "Classification", "Honour", "Tech", "Activity points", "7d evidence", "Observed hours 7d", "Comparison UTC", "Squads UTC", "Roster UTC", "Shortlist", "Contribution hours (UTC)"]


def write_csv(path, cols, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, quoting=csv.QUOTE_ALL); w.writerow(cols)
        for r in rows: w.writerow([r.get(c, "") if isinstance(r, dict) else r[i] for i, c in enumerate(cols)])


def build_site(skipped, used, daily_info):
    SITE.mkdir(parents=True, exist_ok=True)
    rows = player_rows()
    write_csv(SITE / "players.csv", CSV_COLS, rows)
    write_csv(SITE / "kvk.csv", CSV_COLS, [r for r in rows if r["Activity 24h"] == "Confirmed"])
    write_csv(SITE / "squads.csv", CSV_COLS, [r for r in rows if r["Squads"]])
    allis, asamp = load("alliances.json", {}), load("activity.json", {})
    arows = []
    for tag, a in allis.items():
        mine = [r for r in rows if r["Alliance"] == tag]
        conf = sum(1 for r in mine if r["Activity 24h"] == "Confirmed"); broad = sum(1 for r in mine if r["Activity 24h"] in ("Confirmed", "Other evidence"))
        arows.append({"Alliance": tag, "Name": a.get("name"), "Roster": a.get("members"), "Confirmed 24h": conf, "Rate %": round(100 * conf / a["members"]) if a.get("members") else "",
                      "Broader 24h": broad, "Known might": a.get("power"), "Roster UTC": utc(a.get("at")), "Squad readings": sum(1 for r in mine if r["Squads"])})
    arows.sort(key=lambda x: x["Confirmed 24h"], reverse=True)
    write_csv(SITE / "alliances.csv", list(arows[0].keys()) if arows else ["Alliance"], arows)
    hours = [f"{h:02d}:00" for h in range(24)]
    act = []
    for tag in sorted(asamp, key=str.lower):
        cells = {}
        for ts, c, n in asamp[tag]:
            if n: cells.setdefault(utc(ts)[11:13], []).append(100 * c / n)
        act.append({"Alliance": tag, **{hh: round(sum(cells[hh[:2]]) / len(cells[hh[:2]]), 1) if hh[:2] in cells else "" for hh in hours}})
    write_csv(SITE / "activity.csv", ["Alliance"] + hours, act)
    ch = sorted(load("changes.json", []), key=lambda c: c[0], reverse=True)
    write_csv(SITE / "changes.csv", ["Detected UTC", "Alliance", "Change", "Player", "Might"], [[utc(c[0]), c[1], c[2], c[3], c[4]] for c in ch])
    meta = {"updated": utc(NOW_TS), "test_mode": bool(CFG.get("test_mode")), "server": CFG["server"], "skipped": skipped, "requests_this_run": used,
            "daily": daily_info, "days": json.loads((DAILY / "index.json").read_text()) if (DAILY / "index.json").exists() else []}
    (SITE / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (SITE / "players.json").write_text(json.dumps([{k: r[k] for k in ("uid", "Player", "Alliance", "Rank", "Sanctuary", "Might", "Squads", "Kills", "Δ might", "Checks 24h", "Activity 24h", "Classification", "Last contribution UTC", "Contribution hours (UTC)", "Honour", "Tech", "Activity points")} for r in rows], ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--daily", action="store_true"); ap.add_argument("--no-fetch", action="store_true")
    args = ap.parse_args()
    keys = Keys() if not args.no_fetch else None
    skipped, daily_info = ([], None) if args.no_fetch else (hourly(keys), None)
    if keys and (args.daily or NOW.hour == int(CFG.get("daily_hour_utc", 4))):
        done, wanted = daily(keys); daily_info = {"date": TODAY, "players": done, "wanted": wanted}
    if keys: save("keys.json", keys.book)
    build_site(skipped, keys.used if keys else 0, daily_info)
    print(f"Requests used this run: {keys.used if keys else 0}" + (f" · skipped: {', '.join(skipped)}" if skipped else "") + (f" · squads: {daily_info}" if daily_info else ""))


if __name__ == "__main__":
    main()
