#!/usr/bin/env python3
"""Daily snapshot of the alliances in config/alliances.json from the Last Asylum Tracker API.

Writes data/snapshots/YYYY-MM-DD/<server>_<TAG>.json and refreshes data/index.json.
API keys come from environment variables named in config (GitHub repository secrets); they are never written anywhere.
Keys are used in turn: an alliance goes to the first key whose remaining quota covers it and still leaves that key's reserve.
"""
import datetime, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

BASE = "https://api.lastasylumtracker.com/v1"
ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config" / "alliances.json").read_text(encoding="utf-8"))
TODAY = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
OUT = ROOT / "data" / "snapshots" / TODAY


def get(path, key):
    req = urllib.request.Request(BASE + path, headers={"X-API-Key": key, "User-Agent": "kingdom355-tracker"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1)); continue
            raise


class Key:
    def __init__(self, secret, reserve):
        self.secret, self.reserve, self.value = secret, int(reserve), os.environ.get(secret, "").strip()
        self.remaining = None

    def check(self):
        q = (get("/quota", self.value) or {}).get("quota") or {}
        self.remaining = int(q.get("remaining") or 0)
        return self.remaining

    def can_spend(self, n):
        return self.value and self.remaining is not None and self.remaining - n >= self.reserve


def main():
    keys = [Key(k["secret"], os.environ.get("RESERVE_OVERRIDE", k.get("reserve", 50))) for k in CFG["keys"]]
    keys = [k for k in keys if k.value]
    if not keys:
        sys.exit("No API key found: add a repository secret named " + CFG["keys"][0]["secret"])
    for k in keys:
        k.check(); print(f"{k.secret}: {k.remaining} requests left today (keeps {k.reserve})")
    cap = CFG.get("max_players_per_alliance")
    done, skipped, spent = [], [], 0
    for a in CFG["alliances"]:
        server, tag = str(a["server"]), str(a["tag"])
        need = 1 + (cap if cap else 100)  # worst case before we know the member count
        key = next((k for k in keys if k.can_spend(need)), None)
        if not key:
            skipped.append(f"{server}/{tag} (no key with enough quota)"); continue
        try:
            al = get(f"/alliances/{urllib.parse.quote(server)}/{urllib.parse.quote(tag)}?fresh=1", key.value)
        except urllib.error.HTTPError as e:
            skipped.append(f"{server}/{tag} (HTTP {e.code})"); continue
        key.remaining -= 1; spent += 1
        members = sorted(al.get("members") or [], key=lambda m: m.get("power") or 0, reverse=True)
        picked = members[:cap] if cap else members
        rows = []
        for m in picked:
            uid = str(m.get("uid") or m.get("player_id")); lab = m.get("rank_label") or ""
            row = {"uid": uid, "name": m.get("nick_name") or "", "rank": (re.match(r"R[1-5]", lab) or [""])[0],
                   "level": m.get("lv") if m.get("lv") is not None else m.get("level"), "power": m.get("power"),
                   "active": m.get("active"), "squads": None}
            if key.remaining - 1 < key.reserve:
                key = next((k for k in keys if k.can_spend(1)), None)
            if key:
                try:
                    p = get("/players/" + uid, key.value); key.remaining -= 1; spent += 1
                    sq = sorted((s for s in (p.get("squads") or []) if s.get("power") is not None), key=lambda s: s.get("squad") or 0)
                    row["squads"] = [s["power"] for s in sq] or None
                except Exception as e:  # keep the row without squads
                    print(f"  player {uid}: {e}")
                time.sleep(0.25)
            rows.append(row)
        snap = {"date": TODAY, "fetched_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "server": al.get("sid") or int(server), "tag": al.get("abbr") or tag, "name": al.get("name"),
                "power": al.get("power"), "member_count": len(members), "partial": bool(cap), "players": rows}
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / f"{server}_{tag.upper()}.json").write_text(json.dumps(snap, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        done.append(f"{server}/{tag}: {len(rows)} of {len(members)} players")
    build_index()
    print("Fetched:", *done, sep="\n  ")
    if skipped: print("Skipped:", *skipped, sep="\n  ")
    print(f"Requests used: {spent} (+{len(keys)} quota checks)")


def build_index():
    snaps = ROOT / "data" / "snapshots"
    days = sorted(d.name for d in snaps.iterdir() if d.is_dir() and any(d.glob("*.json"))) if snaps.exists() else []
    idx = {"updated": TODAY, "days": {d: sorted(f.name for f in (snaps / d).glob("*.json")) for d in days}}
    (ROOT / "data" / "index.json").write_text(json.dumps(idx, separators=(",", ":")), encoding="utf-8")


if __name__ == "__main__":
    main()
