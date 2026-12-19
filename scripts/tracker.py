#!/usr/bin/env python3
"""Server 355 tracker: one run per hour, built to fit one 1,000-a-day API key.

Member lists  : alliances are polled in tiers (config "tiers"): tier A every hour, tier B every 2 hours, tier C every 6 hours.
                Each poll is 1 request. Joins/leaves, contributions (honour or tech went up) and other activity are detected
                by comparing with the previous poll. Coordinates, shields and online flags are never stored.
Daily pass    : in the first run at or after daily_hour_utc, every home-alliance (DNC) player gets a squad lookup, each
                opponent in config/opponents.json is fetched with squads, and a dated snapshot goes to data/daily/.
Rolling       : every run spends the spare quota on squad lookups for everyone else, oldest reading first, strongest first
                on ties. Spare = what is left after the day's remaining member-list polls, the daily pass if still to come,
                and a safety margin, divided by the runs left before the 00:00 UTC reset.
Outputs       : site/data/ (dashboard CSV/JSON) and latest/ (files the DNC page reads: dnc.json, opp_*.json, server.json,
                players.json, hist/NN.json), rebuilt every run.

State that only the next run needs lives in state/, kept between runs by the workflow cache, never committed.
API keys come from environment variables named in the config.
"""
import argparse, csv, datetime as dt, gzip, io, json, os, re, statistics, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

BASE = os.environ.get("LAT_BASE", "https://api.lastasylumtracker.com/v1")  # LAT_BASE: tests only
ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config" / "alliances.json").read_text(encoding="utf-8"))
OPP_CFG_PATH = ROOT / "config" / "opponents.json"
STATE, SITE, DAILY, LATEST = ROOT / "state", ROOT / "site" / "data", ROOT / "data" / "daily", ROOT / "latest"
NOW = (dt.datetime.fromisoformat(os.environ["FAKE_NOW"]) if os.environ.get("FAKE_NOW") else dt.datetime.now(dt.timezone.utc)).replace(second=0, microsecond=0)  # FAKE_NOW: tests only
NOW_TS, TODAY = int(NOW.timestamp()), NOW.strftime("%Y-%m-%d")
MIDNIGHT = int((NOW.replace(hour=0, minute=0) + dt.timedelta(days=1)).timestamp())
H, D = 3600, 86400
HOME = CFG.get("home", "DNC")
SQ = {"home_daily": True, "opponents_daily": True, "rolling": True, "rolling_only": [], "safety_margin": 30, **(CFG.get("squads") or {})}
TIERS = CFG.get("tiers") or {"A": {"every_hours": 1, "alliances": [HOME]}, "B": {"every_hours": 2, "count": 11}, "C": {"every_hours": 6}}
def every_for(n_keys):
    """Poll interval per tier. every_hours is a number, or a list by number of keys set: [1 key, 2 keys, 3+ keys]."""
    out = {}
    for k, v in TIERS.items():
        e = v.get("every_hours", 1)
        out[k] = int(e[min(n_keys, len(e)) - 1] if isinstance(e, list) else e)
    return out


def by_keys(v, default):
    """A setting that is a number, or a list by number of keys set: [1 key, 2 keys, 3 keys, 4+ keys]."""
    if v is None: v = default
    return int(v[min(N_KEYS, len(v)) - 1] if isinstance(v, list) else v)


EVERY = every_for(1)
N_KEYS = 1
SLACK = 15 * 60  # a run a few minutes early still counts as due
HIST_SHARDS = 16
SLEEP = float(os.environ.get("LAT_SLEEP", "0.25"))


def imported_changes():
    """Joins and leaves from before this tracker existed, kept in data/import/changes-*.csv (Detected UTC, Alliance, Change, Player, Might)."""
    out = []
    for p in sorted((ROOT / "data" / "import").glob("changes-*.csv")):
        for r in csv.DictReader(open(p, encoding="utf-8-sig")):
            try:
                ts = int(dt.datetime.strptime(r["Detected UTC"], "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).timestamp())
                out.append([ts, r["Alliance"], r["Change"], r["Player"], int(r["Might"]) if r.get("Might") else None])
            except Exception:
                continue
    return out


def imported_last_active():
    """Last detected activity of enemy players from before the tracker followed them, kept in data/import/last-active-*.json ({last_active: {uid: epoch}})."""
    out = {}
    for p in sorted((ROOT / "data" / "import").glob("last-active-*.json")):
        try:
            for u, t in (json.loads(p.read_text(encoding="utf-8")).get("last_active") or {}).items():
                if t and t > out.get(u, 0): out[u] = int(t)
        except Exception:
            continue
    return out


def all_changes():
    seen, out = set(), []
    for c in load("changes.json", []) + imported_changes():
        k = (c[0], c[1], c[2], c[3])
        if k not in seen: seen.add(k); out.append(c)
    return [c for c in out if NOW_TS - c[0] <= 30 * D]


def utc(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M") if ts else ""


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None


def load(name, default):
    p = STATE / name
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default
    except Exception:
        return default


def save(name, obj):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / name).write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def dump(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


# ---------- keys and quota: no quota calls; each response reports the key's remaining requests ----------
class Keys:
    def __init__(self):
        self.book = load("keys.json", {})
        self.limit = int(CFG.get("daily_limit", 1000))
        self.keys = [(k["secret"], int(os.environ.get("RESERVE_OVERRIDE", k.get("reserve", 0))), os.environ.get(k["secret"], "").strip()) for k in CFG["keys"]]
        self.keys = [k for k in self.keys if k[2]]
        if not self.keys:
            sys.exit("No API key: add a repository secret named " + CFG["keys"][0]["secret"])
        self.used = 0
        self.spent = {}  # what this run spent, by purpose
        self.by_key = {}  # and by key

    def left(self, secret):
        b = self.book.get(secret)
        return b["remaining"] if b and b.get("date") == TODAY else None  # None = not used yet today (resets 00:00 UTC)

    def spare(self):
        """Requests still usable today across all keys, after each key's reserve."""
        return sum(max(0, (self.limit if self.left(s) is None else self.left(s)) - r) for s, r, _ in self.keys)

    def pick(self, need):
        for secret, reserve, value in self.keys:
            rem = self.left(secret)
            if rem is None or rem - need >= reserve:
                return secret, value
        return None

    def get(self, path, why, need=1):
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
                if e.code == 429:
                    self.book[secret] = {"date": TODAY, "remaining": 0}
                    raise QuotaOut()
                if e.code in (502, 503, 504) and attempt < 2:
                    time.sleep(5 * (attempt + 1)); continue
                self.used += 1; self.spent[why] = self.spent.get(why, 0) + 1
                raise
        self.used += 1; self.spent[why] = self.spent.get(why, 0) + 1
        q = (data or {}).get("quota") if isinstance(data, dict) else None
        if q and q.get("remaining") is not None:
            self.book[secret] = {"date": TODAY, "remaining": int(q["remaining"])}
        elif self.left(secret) is not None:
            self.book[secret]["remaining"] -= 1
        else:
            self.book[secret] = {"date": TODAY, "remaining": self.limit - 1}
        self.by_key[secret] = self.by_key.get(secret, 0) + 1
        return data


class QuotaOut(Exception):
    pass


# ---------- tiers ----------
def kvk_cfg():
    """The KvK enemy, set on the DNC page's Opponents tab: {server, tags}. Its alliances are keyed "SERVER:TAG"."""
    try:
        o = (json.loads(OPP_CFG_PATH.read_text(encoding="utf-8")) if OPP_CFG_PATH.exists() else {}).get("kvk") or {}
    except Exception:
        return None, []
    server = str(o.get("server") or "").strip()
    tags = [str(t).strip() for t in (o.get("tags") or []) if str(t).strip()][:int(TIERS.get("K", {}).get("max_tags", 40))]
    return (server, tags) if server and tags and server != str(CFG["server"]) else (None, [])


def split_key(key):
    return key.split(":", 1) if ":" in key else (str(CFG["server"]), key)


def tier_map():
    allis = load("alliances.json", {})
    a = list(TIERS["A"].get("alliances") or [])
    if CFG.get("test_mode"):
        return {t: "A" for t in a}
    others = [t for t in CFG["alliances"] if t not in a]
    others.sort(key=lambda t: (allis.get(t) or {}).get("power") or 0, reverse=True)
    nb = by_keys(TIERS.get("B", {}).get("count"), 6)  # by number of keys set, like every_hours
    out = {**{t: "A" for t in a}, **{t: "B" for t in others[:nb]}, **{t: "C" for t in others[nb:]}}
    server, tags = kvk_cfg()
    keys = [f"{server}:{t}" for t in tags]
    keys.sort(key=lambda k: (allis.get(k) or {}).get("power") or 0, reverse=True)  # unknown ones are read once, then ranked
    top = by_keys(TIERS.get("K", {}).get("max"), 10)
    for i, k in enumerate(keys):
        out[k] = "K" if i < top or not (allis.get(k) or {}).get("at") else "KC"
    return out


def squad_tiers():
    """Players whose alliance is in one of these tiers get rolling squad lookups."""
    return set(SQ.get("rolling_tiers") or ["A", "B", "K"])


def is_due(last, tier, at=NOW_TS):
    return not last or at - last >= EVERY[tier] * H - SLACK


def polls_left_today(tmap, allis):
    """Member-list polls still to come today after this run (runs are hourly)."""
    runs = [NOW_TS + k * H for k in range(1, 25) if NOW_TS + k * H < MIDNIGHT]
    n = 0
    for t, tier in tmap.items():
        last = (allis.get(t) or {}).get("at") or NOW_TS
        for r in runs:
            if is_due(last, tier, r):
                n += 1; last = r
    return n


# ---------- hourly roster pass ----------
def member_row(m, tag):
    lab = m.get("rank_label") or ""
    return {"name": m.get("nick_name") or m.get("name") or "", "tag": tag, "rank": (re.match(r"R[1-5]", lab) or [""])[0],
            "title": lab.split("·", 1)[1].strip() if "·" in lab else "",
            "lv": m.get("lv") if m.get("lv") is not None else m.get("level"), "power": m.get("power"), "kills": m.get("kills"),
            "honor": m.get("daily_honor"), "tech": m.get("daily_tech"), "act": m.get("active"), "at": NOW_TS}


def hourly(keys, tmap):
    roster = load("roster.json", {})          # uid -> latest player row
    hist = load("hist.json", {})              # uid -> {p: [[ts, power]], c: [ts], o: [ts], seen: [ts]}
    allis = load("alliances.json", {})        # tag -> alliance summary
    asamp = load("activity.json", {})         # tag -> [[ts, contributors, members, hours since previous poll]]
    changes = load("changes.json", [])
    skipped, polled = [], []
    for old in [t for t in allis if t not in tmap]:
        allis.pop(old, None)
        for r in roster.values():
            if r.get("tag") == old: r["tag"] = ""  # no longer tracked: not a "Left"
    for tag, tier in tmap.items():
        if not is_due((allis.get(tag) or {}).get("at"), tier):
            continue
        try:
            srv, short = split_key(tag)
            a = keys.get(f"/alliances/{urllib.parse.quote(srv)}/{urllib.parse.quote(short)}?fresh=1", "kvk polls" if tier == "K" else "polls")
        except QuotaOut:
            skipped.append(tag); continue
        except urllib.error.HTTPError as e:
            skipped.append(f"{tag} (HTTP {e.code})"); continue
        polled.append(tag)
        members = a.get("members") or []
        prev_at = (allis.get(tag) or {}).get("at")
        allis[tag] = {"name": a.get("name"), "power": a.get("power"), "members": len(members), "at": NOW_TS, "rank": (a.get("rank") or {}).get("rank"), "tier": tier, "every": EVERY[tier], "server": srv}
        now_uids, contrib, other = set(), 0, 0
        for m in members:
            uid = str(m.get("uid") or m.get("player_id")); now_uids.add(uid)
            row = member_row(m, tag)
            prev, h = roster.get(uid), hist.setdefault(uid, {"p": [], "c": [], "o": [], "seen": []})
            if prev and prev.get("tag") != tag:
                if prev.get("tag"): changes.append([NOW_TS, prev["tag"], "Left", row["name"], prev.get("power")])  # an empty tag means its leave was logged already
                changes.append([NOW_TS, tag, "Joined", row["name"], row["power"]])
            elif not prev and asamp.get(tag):  # an alliance's first poll lists everyone, which is not a wave of joins
                changes.append([NOW_TS, tag, "Joined", row["name"], row["power"]])
            if prev and NOW_TS - prev.get("at", 0) <= (EVERY[tier] + 1) * H:
                up = lambda k: (row[k] or 0) > (prev.get(k) or 0) or ((row[k] or 0) < (prev.get(k) or 0) and (row[k] or 0) > 0)
                if up("honor") or up("tech"):
                    h["c"].append(NOW_TS); contrib += 1
                elif up("act") or (row["kills"] or 0) > (prev.get("kills") or 0) or (row["power"] or 0) != (prev.get("power") or 0):
                    h["o"].append(NOW_TS); other += 1
            h["seen"].append(NOW_TS); h["p"].append([NOW_TS, row["power"]])
            roster[uid] = {**(prev or {}), **row}
        for uid, r in list(roster.items()):
            if r.get("tag") == tag and uid not in now_uids:
                changes.append([NOW_TS, tag, "Left", r["name"], r.get("power")]); r["tag"] = ""
        if asamp.get(tag) or members:
            asamp.setdefault(tag, []).append([NOW_TS, contrib, len(members), round((NOW_TS - prev_at) / H) if prev_at else 0, contrib + other])
        time.sleep(SLEEP)
    for h in hist.values():
        h["p"] = [x for x in h["p"] if NOW_TS - x[0] <= 26 * H]
        for k in ("c", "o", "seen"): h[k] = [t for t in h[k] if NOW_TS - t <= 7 * D]
    for t in asamp: asamp[t] = [x for x in asamp[t] if NOW_TS - x[0] <= 7 * D]
    changes = [c for c in changes if NOW_TS - c[0] <= 30 * D]
    save("roster.json", roster); save("hist.json", hist); save("alliances.json", allis); save("activity.json", asamp); save("changes.json", changes)
    return skipped, polled


# ---------- squad lookups ----------
def lookup(keys, uid, why):
    """One /players call: squads (in squad order) and the 7-day might gain from the player's history."""
    p = keys.get("/players/" + uid, why)
    sq = sorted((s for s in (p.get("squads") or []) if s.get("power") is not None), key=lambda s: s.get("squad") or 0)
    hist = [h for h in (p.get("history") or []) if h.get("power") is not None and h.get("observed_at")]
    old = [h for h in hist if h["observed_at"] <= NOW_TS - 7 * D]
    base = max(old, key=lambda h: h["observed_at"]) if old else (min(hist, key=lambda h: h["observed_at"]) if hist and NOW_TS - min(h["observed_at"] for h in hist) >= 6 * D else None)
    return [s["power"] for s in sq], base


def home_daily(keys):
    roster, squads, home = load("roster.json", {}), load("squads.json", {}), load("home.json", {})
    mine = sorted([(u, r) for u, r in roster.items() if r.get("tag") == HOME], key=lambda x: x[1].get("power") or 0, reverse=True)
    if CFG.get("test_mode"): mine = mine[:int(CFG.get("test_players_per_alliance", 1))]
    done = 0
    for uid, r in mine:
        try:
            sq, base = lookup(keys, uid, "home squads")
        except QuotaOut:
            break
        except Exception as e:
            print(f"  player {uid}: {e}"); continue
        if sq: squads[uid] = {"sq": sq, "at": NOW_TS, "g7": (r["power"] - base["power"]) if base and r.get("power") is not None else None}
        home[uid] = {"gain7": (r["power"] - base["power"]) if base and r.get("power") is not None else None, "at": NOW_TS}
        done += 1; time.sleep(SLEEP)
    save("squads.json", squads); save("home.json", home)
    return done, len(mine)


def opponents(keys, force_daily):
    """Fetch each configured opponent (member list + every player's squads) once a day, or at once when the config changes."""
    try:
        cfg = json.loads(OPP_CFG_PATH.read_text(encoding="utf-8")) if OPP_CFG_PATH.exists() else {}
    except Exception:
        cfg = {}
    if CFG.get("test_mode") or not SQ["opponents_daily"]:
        return {}
    meta, report, cache = load("opp_meta.json", {}), {}, {}
    for key in ("ad", "elixirA", "elixirB"):
        o = cfg.get(key) or {}
        server, tag = str(o.get("server") or "").strip(), str(o.get("tag") or "").strip()
        if not server or not tag:
            meta.pop(key, None); (STATE / f"opp_{key}.json").unlink(missing_ok=True); continue
        m = meta.get(key) or {}
        same = m.get("server") == server and (m.get("tag") or "").lower() == tag.lower()
        if same and (m.get("date") == TODAY or not force_daily):
            continue
        ck = (server, tag.lower())
        if ck in cache:
            snap = cache[ck]
        else:
            snap = fetch_full(keys, server, tag); cache[ck] = snap
        snap = {**snap, "setServer": server, "setTag": tag}
        save(f"opp_{key}.json", snap)
        meta[key] = {"server": server, "tag": tag, "date": TODAY}
        report[key] = snap.get("error") or f"{len(snap.get('members') or [])} players"
    save("opp_meta.json", meta)
    return report


def fetch_full(keys, server, tag):
    try:
        a = keys.get(f"/alliances/{urllib.parse.quote(server)}/{urllib.parse.quote(tag)}?fresh=1", "opponents")
    except QuotaOut:
        return {"error": "quota_out", "asOf": iso(NOW_TS)}
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}", "asOf": iso(NOW_TS)}
    out = []
    for x in a.get("members") or []:
        uid = str(x.get("uid") or x.get("player_id")); r = member_row(x, a.get("abbr") or tag)
        m = {"uid": uid, "name": r["name"], "rank": r["rank"], "title": r["title"], "lv": r["lv"], "power": r["power"], "active": r["act"], "honor": r["honor"], "tech": r["tech"], "squads": None, "gain7": None}
        try:
            sq, base = lookup(keys, uid, "opponents")
            m["squads"] = sq or None
            if base and m["power"] is not None: m["gain7"] = m["power"] - base["power"]
        except QuotaOut:
            pass
        except Exception:
            pass
        out.append(m); time.sleep(SLEEP)
    return {"asOf": iso(NOW_TS), "server": a.get("sid"), "tag": a.get("abbr"), "name": a.get("name"), "power": a.get("power"), "members": out}


def rolling(keys, budget, tmap):
    roster, squads = load("roster.json", {}), load("squads.json", {})
    st = squad_tiers()
    only = set(SQ.get("rolling_only") or []) or {t for t, tier in tmap.items() if tier in st}
    day = NOW_TS // D
    fresh = lambda u: (squads.get(u) or {}).get("at", 0) // D == day
    order = lambda x: ((squads.get(x[0]) or {}).get("at", 0) // D, -(x[1].get("power") or 0))  # oldest reading first, strongest on ties
    cand = sorted([(u, r) for u, r in roster.items() if r.get("tag") and r["tag"] != HOME and (not only or r["tag"] in only) and not fresh(u)], key=order)
    # KvK priority: each side's strongest players by might are read every day, before the rotation
    topn = by_keys(SQ.get("daily_top_per_side"), 150)
    if topn:
        prio = set()
        for side in (lambda t: ":" not in t, lambda t: ":" in t):
            ps = sorted([(u, r) for u, r in roster.items() if r.get("tag") and side(r["tag"]) and r["tag"] in only], key=lambda x: -(x[1].get("power") or 0))[:topn]
            prio.update(u for u, _ in ps)
        cand.sort(key=lambda x: (0 if x[0] in prio else 1,) + order(x))
    if len(cand) < budget and not SQ.get("rolling_only") and SQ.get("spill_over", True):
        # everyone in the main tiers is read today: spend the rest on the other tracked alliances
        cand += sorted([(u, r) for u, r in roster.items() if r.get("tag") and r["tag"] != HOME and r["tag"] not in only and not fresh(u)], key=order)
    done = 0
    for uid, r in cand[:budget]:
        try:
            sq, _base = lookup(keys, uid, "rolling squads")
        except QuotaOut:
            break
        except Exception as e:
            print(f"  player {uid}: {e}"); continue
        g7 = (r["power"] - _base["power"]) if _base and r.get("power") is not None else None
        squads[uid] = {"sq": sq, "at": NOW_TS, "g7": g7} if sq else {**(squads.get(uid) or {"sq": []}), "at": NOW_TS, "g7": g7}
        done += 1; time.sleep(SLEEP)
    save("squads.json", squads)
    return done, len(cand)


def snapshot():
    rows = player_rows()
    allis = load("alliances.json", {})
    DAILY.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    body = {"date": TODAY, "fields": ["uid", "name", "tag", "lv", "power", "kills", "squads", "squads_at", "checks24", "act_points"],
            "alliances": {t: {k: a.get(k) for k in ("name", "power", "members", "rank", "tier")} for t, a in allis.items()},
            "players": [[r["uid"], r["Player"], r["Alliance"], r["Sanctuary"], r["Might"], r["Kills"], r["Squads"], r["_sq_at"], r["Checks 24h"], r["Activity points"]] for r in rows]}
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
        g.write(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
    (DAILY / f"{TODAY}.json.gz").write_bytes(buf.getvalue())
    days = sorted(p.name[:10] for p in DAILY.glob("*.json.gz"))
    (DAILY / "index.json").write_text(json.dumps(days), encoding="utf-8")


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
        sqd = squads.get(uid) or {}
        sq = sqd.get("sq") or []
        act24 = "Confirmed" if c24 else "Other evidence" if o24 else "No detection" if span >= 3 * H else "Unknown"
        if span < 23 * H and not c24: cls = "Insufficient history"
        elif len(c24) >= 5: cls = "Highly active"
        elif c24: cls = "Active - contribution"
        elif o24: cls = "Active - other evidence"
        else: cls = "Inactive"
        out.append({"uid": uid, "Player": r["name"], "Alliance": r["tag"], "Rank": r.get("rank", ""), "Sanctuary": r.get("lv"), "Might": r.get("power"),
                    "Squad 1": sq[0] if len(sq) > 0 else "", "Squad 2": sq[1] if len(sq) > 1 else "", "Best squad": max(sq) if sq else "", "Squads": sq, "_sq_at": sqd.get("at") if sq else None,
                    "Kills": r.get("kills"), "Δ might": (r.get("power") or 0) - cmp_pw if cmp_pw is not None and cmp_ts != NOW_TS else "",
                    "Checks 24h": len(c24), "Activity 24h": act24, "Last contribution UTC": utc(max(h["c"])) if h["c"] else "", "Classification": cls,
                    "Honour": r.get("honor"), "Tech": r.get("tech"), "Activity points": r.get("act"),
                    "7d evidence": "Confirmed" if h["c"] else "Other evidence" if h["o"] else "No detection",
                    "Observed hours 7d": len({utc(t)[11:13] for t in h["c"]}), "Comparison UTC": utc(cmp_ts) if cmp_ts and cmp_ts != NOW_TS else "",
                    "Squads UTC": utc(sqd.get("at")), "Roster UTC": utc(r.get("at")), "Shortlist": "Yes" if r["name"] in short else "No",
                    "Contribution hours (UTC)": " ".join(sorted({utc(t)[11:13] for t in c24}))})
    out.sort(key=lambda x: x["Might"] or 0, reverse=True)
    return out


CSV_COLS = ["Player", "Alliance", "Rank", "Sanctuary", "Might", "Squad 1", "Squad 2", "Best squad", "Kills", "Δ might", "Checks 24h", "Activity 24h", "Last contribution UTC",
            "Classification", "Honour", "Tech", "Activity points", "7d evidence", "Observed hours 7d", "Comparison UTC", "Squads UTC", "Roster UTC", "Shortlist", "Contribution hours (UTC)"]


def write_csv(path, cols, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, quoting=csv.QUOTE_ALL); w.writerow(cols)
        for r in rows: w.writerow([r.get(c, "") if isinstance(r, dict) else r[i] for i, c in enumerate(cols)])


def hourly_profile(asamp, broad=False):
    """Average share of members seen contributing (broad: seen doing anything), by UTC hour, over the last 7 days. Polls every N hours are spread over the hours they cover."""
    out = {}
    for tag, xs in asamp.items():
        cells = {}
        for x in xs:
            if broad and len(x) < 5: continue
            ts, c, n = x[0], (x[4] if broad else x[1]), x[2]; span = max(1, x[3] if len(x) > 3 and x[3] else 1)
            if not n: continue
            for k in range(min(span, 6)):
                cells.setdefault(int(utc(ts - k * H)[11:13]), []).append(100 * c / n / span)
        out[tag] = [round(sum(cells[h]) / len(cells[h]), 1) if h in cells else None for h in range(24)]
    return out


def build_site(skipped, used, run_info):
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
                      "Broader 24h": broad, "Known might": a.get("power"), "Polled every (h)": a.get("every", 1), "Roster UTC": utc(a.get("at")), "Squad readings": sum(1 for r in mine if r["Squads"])})
    arows.sort(key=lambda x: x["Confirmed 24h"], reverse=True)
    write_csv(SITE / "alliances.csv", list(arows[0].keys()) if arows else ["Alliance"], arows)
    hours = [f"{h:02d}:00" for h in range(24)]
    prof = hourly_profile(asamp)
    write_csv(SITE / "activity.csv", ["Alliance"] + hours, [{"Alliance": t, **{hh: (prof[t][i] if prof[t][i] is not None else "") for i, hh in enumerate(hours)}} for t in sorted(prof, key=str.lower)])
    ch = sorted(all_changes(), key=lambda c: c[0], reverse=True)
    write_csv(SITE / "changes.csv", ["Detected UTC", "Alliance", "Change", "Player", "Might"], [[utc(c[0]), c[1], c[2], c[3], c[4]] for c in ch])
    meta = {"updated": utc(NOW_TS), "test_mode": bool(CFG.get("test_mode")), "server": CFG["server"], "skipped": skipped, "requests_this_run": used,
            "run": run_info, "days": json.loads((DAILY / "index.json").read_text()) if (DAILY / "index.json").exists() else []}
    (SITE / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (SITE / "players.json").write_text(json.dumps([{k: r[k] for k in ("uid", "Player", "Alliance", "Rank", "Sanctuary", "Might", "Squads", "Kills", "Δ might", "Checks 24h", "Activity 24h", "Classification", "Last contribution UTC", "Contribution hours (UTC)", "Honour", "Tech", "Activity points")} for r in rows], ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def read_days():
    out = []
    for p in sorted(DAILY.glob("*.json.gz")):
        try:
            d = json.loads(gzip.decompress(p.read_bytes()))
        except Exception:
            continue
        rows = []
        for x in d.get("players") or []:
            x = list(x) + [None] * (10 - len(x))
            rows.append({"uid": str(x[0]), "name": x[1], "tag": x[2], "lv": x[3], "power": x[4], "kills": x[5], "sq": x[6] or [], "sq_at": x[7], "checks": x[8], "act": x[9]})
        out.append((d.get("date") or p.name[:10], rows, d.get("alliances") or {}))
    return out


def med(v):
    return round(statistics.median(v)) if v else None


def build_latest(keys, run_info):
    """Files for the DNC page, read from the 'latest' branch by its morning sync."""
    LATEST.mkdir(parents=True, exist_ok=True)
    roster, squads, home, allis = load("roster.json", {}), load("squads.json", {}), load("home.json", {}), load("alliances.json", {})
    quota = None
    if keys:
        s = keys.keys[0][0]; quota = {"limit": keys.limit, "remaining": keys.left(s), "resets": "00:00 UTC"}
    # dnc.json: same shape as the page's meta/tracker document
    mine = sorted([(u, r) for u, r in roster.items() if r.get("tag") == HOME], key=lambda x: x[1].get("power") or 0, reverse=True)
    ha = allis.get(HOME) or {}
    if mine:
        dump(LATEST / "dnc.json", {"asOf": iso(ha.get("at")), "squadsAsOf": iso(max([(home.get(u) or {}).get("at") or 0 for u, _ in mine]) or None), "source": "github",
                                   "server": CFG["server"], "tag": HOME, "name": ha.get("name"), "power": ha.get("power"), "quota": quota,
                                   "members": [{"uid": u, "name": r["name"], "rank": r.get("rank", ""), "title": r.get("title", ""), "lv": r.get("lv"), "power": r.get("power"),
                                                "active": r.get("act"), "honor": r.get("honor"), "tech": r.get("tech"), "squads": (squads.get(u) or {}).get("sq") or None,
                                                "gain7": (home.get(u) or {}).get("gain7")} for u, r in mine]})
    for key in ("ad", "elixirA", "elixirB"):
        p = STATE / f"opp_{key}.json"
        if p.exists(): (LATEST / f"opp_{key}.json").write_bytes(p.read_bytes())
        else: (LATEST / f"opp_{key}.json").unlink(missing_ok=True)
    # server.json: one point per alliance per day, plus the current table, hourly activity and recent joins/leaves
    days = read_days()
    dates = [d for d, _, _ in days]
    series, prev_tag, prev_tags = {}, {}, set()
    for i, (date, rows, ainfo) in enumerate(days):
        by = {}
        for r in rows:
            if r["tag"]: by.setdefault(r["tag"], []).append(r)
        now_tag = {r["uid"]: r["tag"] for r in rows}
        joins, leaves = {}, {}
        if i:
            for u, t in now_tag.items():
                if prev_tag.get(u) != t and t: joins[t] = joins.get(t, 0) + 1
            for u, t in prev_tag.items():
                if t and now_tag.get(u) != t: leaves[t] = leaves.get(t, 0) + 1
        day_ts = int(dt.datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp())
        for tag, ms in by.items():
            s = series.setdefault(tag, {k: [None] * len(days) for k in ("members", "might", "kills", "sq_med", "sq_mean", "lv27", "active", "joins", "leaves")})
            best = [max(r["sq"]) for r in ms if r["sq"] and (not r["sq_at"] or day_ts + D - r["sq_at"] <= 14 * D)]
            chk = [r for r in ms if r["checks"] is not None]
            s["members"][i] = len(ms); s["might"][i] = sum(r["power"] or 0 for r in ms); s["kills"][i] = sum(r["kills"] or 0 for r in ms)
            s["sq_med"][i] = med(best); s["sq_mean"][i] = round(sum(best) / len(best)) if best else None
            s["lv27"][i] = sum(1 for r in ms if (r["lv"] or 0) >= 27)
            s["active"][i] = round(100 * sum(1 for r in chk if r["checks"]) / len(ms)) if chk else None
            if i and tag in prev_tags: s["joins"][i] = joins.get(tag, 0); s["leaves"][i] = leaves.get(tag, 0)
        prev_tag, prev_tags = now_tag, set(by)
    rows = player_rows()
    table = []
    kvs = kvk_cfg()[0]
    def current(tag):  # our own alliances, and the KvK enemy set now (earlier enemies drop out of the table)
        return ":" not in tag or split_key(tag)[0] == kvs
    for tag, a in allis.items():
        if not current(tag): continue
        ms = [r for r in rows if r["Alliance"] == tag]
        best = [r["Best squad"] for r in ms if r["Best squad"] != ""]
        table.append({"tag": tag, "server": a.get("server") or str(CFG["server"]), "name": a.get("name"), "rank": a.get("rank"), "tier": a.get("tier"), "every": a.get("every", 1), "members": a.get("members"), "power": a.get("power"),
                      "might": sum(r["Might"] or 0 for r in ms), "sq_med": med(best), "sq_n": len(best), "active24": sum(1 for r in ms if r["Activity 24h"] == "Confirmed"), "polled": iso(a.get("at"))})
    if days:  # alliances only known from the latest snapshot (e.g. before the first live poll)
        li = len(days) - 1
        for tag, a in (days[-1][2] or {}).items():
            if any(x["tag"] == tag for x in table) or tag not in series or not current(tag): continue
            sr = series[tag]
            table.append({"tag": tag, "server": split_key(tag)[0], "name": a.get("name"), "rank": a.get("rank"), "tier": a.get("tier"), "every": EVERY.get(a.get("tier") or "A", 1),
                          "members": sr["members"][li], "power": a.get("power") or sr["might"][li], "might": sr["might"][li], "sq_med": sr["sq_med"][li],
                          "sq_n": sum(1 for r in days[-1][1] if r["tag"] == tag and r["sq"]), "active24": 0, "polled": None})
    table.sort(key=lambda x: x["power"] or 0, reverse=True)
    hist_all = load("hist.json", {})
    foes = sorted([(u, r) for u, r in roster.items() if ":" in (r.get("tag") or "") and (allis.get(r["tag"]) or {}).get("tier") == "K"], key=lambda x: -(x[1].get("power") or 0))[:60]
    watch = {}
    for u, r in foes:
        h = hist_all.get(u) or {}
        cnt = [0] * 24
        for t in (h.get("c") or []) + (h.get("o") or []):
            if NOW_TS - t <= 7 * D: cnt[int(utc(t)[11:13])] += 1
        watch[u] = cnt
    ch = sorted(all_changes(), key=lambda c: c[0], reverse=True)[:300]
    dump(LATEST / "server.json", {"updated": iso(NOW_TS), "server": CFG["server"], "kvk_server": kvs, "home": HOME, "days": dates, "series": series, "table": table,
                                  "hourly": hourly_profile(load("activity.json", {})), "hourly_any": hourly_profile(load("activity.json", {}), True), "watch": watch, "changes": [[iso(c[0]), c[1], c[2], c[3], c[4]] for c in ch], "run": run_info})
    # players.json (search index) and hist/NN.json (each player's daily history, sharded by uid)
    shards, index, last, k_hist, b_hist = [{} for _ in range(HIST_SHARDS)], {}, {}, {}, {}
    hist = load("hist.json", {})
    def act7(u):  # 2: contributed in the last 7 days, 1: other activity, 0: seen but no activity, None: not watched
        h = hist.get(u)
        if not h or not h.get("seen"): return None
        return 2 if h.get("c") else 1 if h.get("o") else 0
    for i, (date, prows, _) in enumerate(days):
        for r in prows:
            u = r["uid"]
            try: sh = int(u) % HIST_SHARDS
            except ValueError: sh = sum(map(ord, u)) % HIST_SHARDS
            e = shards[sh].setdefault(u, {"n": r["name"], "r": [], "s": []})
            e["n"] = r["name"]
            e["r"].append([i, r["tag"], r["lv"], r["power"], r["kills"], r["checks"], r["act"]])
            if r["sq"]:
                at = utc(r["sq_at"])[:10] if r["sq_at"] else date
                if not e["s"] or e["s"][-1][0] != at: e["s"].append([at, r["sq"]])
            last[u] = [r["name"], r["tag"], r["power"], r["lv"], r["sq"][0] if r["sq"] else None, max(r["sq"]) if r["sq"] else None]
            k_hist.setdefault(u, {})[i] = r["kills"]
            if r["sq"]: b_hist.setdefault(u, {})[i] = max(r["sq"])
    # extra fields: 7-day might gain (from the tracker's own history, read with each squad lookup), kills, all squads, kills gained over up to 7 days
    li = len(days) - 1
    for u, row in last.items():
        sqd = squads.get(u) or {}
        g7 = sqd.get("g7") if sqd.get("g7") is not None else (home.get(u) or {}).get("gain7")
        kh = k_hist.get(u, {}); kn = kh.get(li)
        ref = next((kh[j] for j in range(max(0, li - 7), li) if kh.get(j) is not None), None)
        bh = b_hist.get(u, {}); bnow = max(sqd["sq"]) if sqd.get("sq") else bh.get(li)
        bref = next((bh[j] for j in range(max(0, li - 7), li) if bh.get(j) is not None), None)
        row += [g7, kn, sqd.get("sq") or [], (kn - ref) if kn is not None and ref is not None else None,
                (bnow - bref) if bnow is not None and bref is not None else None, act7(u)]
    index.update(last)  # [name, tag, might, level, squad 1, strongest squad, might 7d, kills, squads, kills gained, strongest squad change, activity 7d, last active]
    for u, r in roster.items():  # players seen since the last snapshot
        if r.get("tag") and u not in index:
            sq = (squads.get(u) or {}).get("sq") or []
            g7 = (squads.get(u) or {}).get("g7")
            index[u] = [r["name"], r["tag"], r.get("power"), r.get("lv"), sq[0] if sq else None, max(sq) if sq else None, g7, r.get("kills"), sq, None, None, act7(u)]
    # last active (enemy players only: our own members' online habits are never published): newest detected activity, from our polls or the imported list
    seed = imported_last_active()
    for u, row in index.items():
        while len(row) < 12: row.append(None)
        if ":" not in str(row[1] or ""):
            row.append(None); continue
        h = hist.get(u) or {}
        mine = max((h.get("c") or []) + (h.get("o") or []), default=0)
        t = max(mine, seed.get(u, 0))
        row.append(t or None)
    dump(LATEST / "players.json", {"updated": iso(NOW_TS), "shards": HIST_SHARDS, "days": dates, "fields": ["name", "tag", "might", "level", "squad1", "best_squad", "might_7d", "kills", "squads", "kills_gain", "best_squad_change", "activity_7d", "last_active"],
                                    "kills_gain_days": min(7, max(0, len(dates) - 1)), "players": index})
    for k, sh in enumerate(shards):
        dump(LATEST / "hist" / f"{k:02d}.json", {"days": dates, "p": sh})


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--daily", action="store_true"); ap.add_argument("--no-fetch", action="store_true")
    args = ap.parse_args()
    keys = Keys() if not args.no_fetch else None
    run = {"at": iso(NOW_TS)}
    skipped = []
    if keys:
        global N_KEYS
        N_KEYS = len(keys.keys)
        EVERY.update(every_for(N_KEYS))
        run["keys_set"] = len(keys.keys)
        tmap = tier_map()
        skipped, polled = hourly(keys, tmap)
        run["polled"] = polled
        last_daily = load("daily_done.json", {}).get("date")
        daily_now = args.daily or (last_daily != TODAY and NOW.hour >= int(CFG.get("daily_hour_utc", 4)))
        if daily_now:
            if SQ["home_daily"]:
                done, wanted = home_daily(keys); run["home_squads"] = f"{done}/{wanted}"
            run["opponents"] = opponents(keys, True)
            snapshot(); save("daily_done.json", {"date": TODAY}); run["snapshot"] = TODAY
        else:
            rep = opponents(keys, False)  # a changed opponent is fetched at once
            if rep: run["opponents"] = rep
        if SQ["rolling"] and not CFG.get("test_mode"):
            allis = load("alliances.json", {})
            reserve = polls_left_today(tmap, allis) + int(SQ["safety_margin"])
            if load("daily_done.json", {}).get("date") != TODAY:
                opp_n = len({(str(o.get("server")), str(o.get("tag")).lower()) for o in (json.loads(OPP_CFG_PATH.read_text()) if OPP_CFG_PATH.exists() else {}).values() if isinstance(o, dict) and o.get("server") and o.get("tag")})
                reserve += (allis.get(HOME) or {}).get("members", 100) + 101 * opp_n
            runs_left = max(1, (MIDNIGHT - NOW_TS + H - 1) // H)
            budget = max(0, keys.spare() - reserve) // runs_left
            done, pool = rolling(keys, budget, tmap) if budget else (0, 0)
            run["rolling"] = {"budget": budget, "done": done, "reserve_for_rest_of_day": reserve, "runs_left": runs_left}
        run["spent"] = keys.spent
        owner = {k["secret"]: k.get("owner", k["secret"]) for k in CFG["keys"]}
        run["spent_by_key"] = {owner[s]: n for s, n in keys.by_key.items()}
        save("keys.json", keys.book)
        log = load("spend_log.json", [])
        log.append([iso(NOW_TS), keys.spent]); save("spend_log.json", [x for x in log if x[0] >= iso(NOW_TS - 8 * D)])
        run["spent_today"] = {}
        for at, sp in load("spend_log.json", []):
            if at[:10] == TODAY:
                for k, v in sp.items(): run["spent_today"][k] = run["spent_today"].get(k, 0) + v
    build_site(skipped, keys.used if keys else 0, run)
    build_latest(keys, run)
    print(json.dumps({"requests_this_run": keys.used if keys else 0, **run}, ensure_ascii=False))


if __name__ == "__main__":
    main()
