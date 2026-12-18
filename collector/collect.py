"""Read a Palworld world save over SFTP and write public stats to docs/data/stats.json.

Usage: python collector/collect.py [--local WORLD_DIR --ini PalWorldSettings.ini]
Env for SFTP mode: SFTP_HOST, SFTP_PORT, SFTP_USER, SFTP_KEY (key path), SFTP_KNOWN_HOSTS (optional path)
Only names and game stats are published: never IDs, platform accounts, IPs or passwords.
"""
import argparse, collections, contextlib, io, json, os, re, struct, subprocess, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

import ooz
from palworld_save_tools.archive import FArchiveReader
from palworld_save_tools.gvas import GvasFile
from palworld_save_tools.paltypes import PALWORLD_TYPE_HINTS as HINTS

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "data" / "stats.json"
PAL_NAMES = json.loads((Path(__file__).parent / "pal_names.json").read_text("utf-8"))
TICKS = 10_000_000  # per second
SAVED_RECENTLY = 10 * 60

# The library predates this property type (used in PS5 players' saves).
_property = FArchiveReader.property
def _patched(self, type_name, size, path, nested_caller_path=""):
    if type_name == "UInt64Property":
        return {"id": self.optional_guid(), "value": self.u64(), "type": type_name}
    return _property(self, type_name, size, path, nested_caller_path)
FArchiveReader.property = _patched


def val(x):
    while isinstance(x, dict) and "value" in x:
        x = x["value"]
    return x


def load_sav(path):
    d = Path(path).read_bytes()
    size, csize = struct.unpack("<II", d[:8])
    if d[8:11] != b"PlM":
        raise ValueError(f"Unsupported save format {d[8:12]!r}")
    raw = ooz.decompress(d[12:12 + csize], size)
    with contextlib.redirect_stdout(io.StringIO()):
        return GvasFile.read(raw, HINTS, {}, allow_nan=True).properties


def raw_bytes(entry):
    x = val(entry["value"]["RawData"])
    return bytes(x["values"] if isinstance(x, dict) else x)


def characters(world):
    for e in val(world.get("CharacterSaveParameterMap", [])) or []:
        with contextlib.redirect_stdout(io.StringIO()):
            obj = FArchiveReader(raw_bytes(e), HINTS, {}, allow_nan=True).properties_until_end()
        yield str(val(e["key"]["PlayerUId"])), obj["SaveParameter"]["value"]


def fstring(b, o):
    """Return (text, next offset), or None if there is no string at o."""
    if o + 4 > len(b):
        return None
    n = struct.unpack_from("<i", b, o)[0]
    if n == 0:
        return "", o + 4
    size, enc, end = (n, "utf-8", 1) if n > 0 else (-n * 2, "utf-16-le", 2)
    if size > 400 or o + 4 + size > len(b):
        return None
    try:
        return b[o + 4:o + 4 + size - end].decode(enc), o + 4 + size
    except UnicodeDecodeError:
        return None


def uid_bytes(uid):
    """On-disk form of a UID: four little-endian 32-bit words."""
    h = bytes.fromhex(uid.replace("-", ""))
    return b"".join(h[i:i + 4][::-1] for i in range(0, 16, 4))


def guilds(world, players):
    """Return [{name, uids, last_online{uid: ticks}}]."""
    out = []
    for e in val(world.get("GroupSaveDataMap", [])) or []:
        if "::Guild" not in str(val(e["value"]["GroupType"])):
            continue
        b = raw_bytes(e)
        seen = {}
        for uid, name in players.items():
            key, at = uid_bytes(uid), -1
            while (at := b.find(key, at + 1)) >= 0:
                s = fstring(b, at + 24)  # uid, int64 last online, name
                if s and s[0] == name:
                    seen[uid] = struct.unpack_from("<q", b, at + 16)[0]
        # id, group name, member handles (32 bytes each), then the guild name further on
        _, o = fstring(b, 16)
        o += 4 + 32 * struct.unpack_from("<I", b, o)[0]
        name = None
        for i in range(o, min(o + 400, len(b) - 4)):
            s = fstring(b, i)
            if s and len(s[0]) >= 2 and s[0].isprintable():
                name = s[0]
                break
        out.append({"name": name or "Unnamed Guild", "last_online": seen})
    return out


PALDECK = {p["id"].lower(): p["id"] for p in json.loads((Path(__file__).with_name("paldeck.json")).read_text("utf-8"))}


def pal_name(cid):
    base = re.sub(r"^(BOSS|Boss)_", "", cid)
    return PAL_NAMES.get(base.lower()) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", base.replace("_", " "))


def num(sp, key, default=0):
    x = val(sp.get(key, default))
    return x if isinstance(x, (int, float)) else default


def records(path):
    """Progress counters from a player's own file. Missing keys mean nothing happened yet."""
    if not path.exists():
        return {}
    save = val(load_sav(path)["SaveData"])
    rec = val(save.get("RecordData", {})) or {}
    entries = lambda k: val(rec.get(k, [])) or []
    count = lambda k: {str(val(e["key"])): int(val(e["value"]) or 0) for e in entries(k)}
    flags = lambda k: sum(1 for e in entries(k) if val(e["value"]))
    number = lambda k: int(val(rec.get(k, 0)) or 0)
    caught = count("PalCaptureCount")
    crafted = count("CraftItemCount")
    return {
        "caught": sum(caught.values()),
        "favCatch": [[PALDECK.get(k.lower(), k), n] for k, n in sorted(caught.items(), key=lambda kv: -kv[1])[:3] if n],
        "deck": sorted(PALDECK[k.lower()] for k, n in caught.items() if n and k.lower() in PALDECK),
        "species": sum(1 for n in caught.values() if n),
        "bosses": sum(1 for e in entries("NormalBossDefeatFlag") if val(e["value"])),
        "towers": sum(count("TowerBossDefeatCount").values()),
        "dungeons": number("NormalDungeonClearCount") + number("FixedDungeonClearCount"),
        "camps": number("CampConqueredCount"),
        "effigies": number("RelicPossessNum"),
        "spheres": sum(n for k, n in crafted.items() if "sphere" in k.lower()),
        "crafted": sum(crafted.values()),
        "areas": flags("FindAreaFlagMap"),
        "fastTravel": flags("FastTravelPointUnlockFlag"),
        "notes": flags("NoteObtainForInstanceFlag"),
        "npcs": len(entries("NPCTalkCountMap")),
        "seen": flags("PaldeckUnlockFlag"),
        "technologies": len((val(save.get("UnlockedRecipeTechnologyNames", {})) or {}).get("values", [])),
    }


def best_iv(owned):
    """The Pal with the highest combined talents (each 0-100)."""
    if not owned:
        return None
    p = max(owned, key=lambda p: (p["hp"] + p["atk"] + p["def"], p["level"]))
    return {k: p[k] for k in ("name", "id", "level", "hp", "atk", "def", "lucky", "alpha")}


FEED_SIZE = 60
EVENTS = [  # (stat, message for an increase)
    ("lucky", lambda d, p: "found a Lucky Pal" if d == 1 else f"found {d} Lucky Pals"),
    ("towers", lambda d, p: "beat a tower boss" if d == 1 else f"beat {d} tower bosses"),
    ("bosses", lambda d, p: "defeated a field boss" if d == 1 else f"defeated {d} field bosses"),
    ("species", lambda d, p: f"added {d} new species to the Paldeck ({p['species']} total)"),
    ("dungeons", lambda d, p: "cleared a dungeon" if d == 1 else f"cleared {d} dungeons"),
    ("camps", lambda d, p: "conquered an enemy camp" if d == 1 else f"conquered {d} enemy camps"),
    ("alphas", lambda d, p: "tamed an Alpha Pal" if d == 1 else f"tamed {d} Alpha Pals"),
]


def feed(previous, players, when):
    """Compare with the last snapshot and add what changed to the activity feed."""
    old = {p["name"]: p for p in previous.get("players", [])}
    events = list(previous.get("feed", []))
    if old:  # skip the very first run, or every stat would count as new
        new = []
        for p in players:
            before = old.get(p["name"])
            if before is None:
                new.append({"t": when, "who": p["name"], "kind": "join", "text": "joined the server"})
                continue
            if p["level"] > before.get("level", p["level"]):
                new.append({"t": when, "who": p["name"], "kind": "level", "text": f"reached level {p['level']}"})
            for key, say in EVENTS:
                d = p.get(key, 0) - before.get(key, p.get(key, 0))
                if d > 0:
                    new.append({"t": when, "who": p["name"], "kind": key, "text": say(d, p)})
        events = new + events
    return events[:FEED_SIZE]


MILESTONES = [10, 20, 30, 40, 50, 60]
FIRSTS = [("bosses", "First field boss"), ("towers", "First tower boss"), ("dungeons", "First dungeon cleared"),
          ("lucky", "First Lucky Pal"), ("alphas", "First Alpha Pal tamed"), ("camps", "First enemy camp")]


def records_wall(previous, players, when):
    """Server firsts stay forever once claimed; best-ever values update when beaten."""
    firsts = {r["id"]: r for r in previous.get("records", {}).get("firsts", [])}
    known = "records" in previous  # on the first run we cannot know who was really first or when
    claim = lambda rid, label, who: firsts.setdefault(rid, {"id": rid, "label": label, "who": who, "t": when if known else None})
    by_level = sorted(players, key=lambda p: (-p["level"], -p["exp"]))
    for m in MILESTONES:
        if by_level and by_level[0]["level"] >= m:
            claim(f"lv{m}", f"First to level {m}", by_level[0]["name"])
    for key, label in FIRSTS:
        top = max(players, key=lambda p: p.get(key, 0), default=None)
        if top and top.get(key, 0) > 0:
            claim(key, label, top["name"])
    best = {r["id"]: r for r in previous.get("records", {}).get("best", [])}
    def beat(rid, label, who, value, shown):
        if value and (rid not in best or value > best[rid]["value"]):
            best[rid] = {"id": rid, "label": label, "who": who, "value": value, "shown": shown, "t": when}
    for p in players:
        if p["topPals"]:
            top = p["topPals"][0]
            beat("palLevel", "Highest level Pal", p["name"], top["level"], f"{top['name']} Lv {top['level']}")
        if p.get("bestIv"):
            iv = p["bestIv"]
            total = iv["hp"] + iv["atk"] + iv["def"]
            beat("iv", "Best IV Pal", p["name"], total, f"{iv['name']} {total}/300")
        beat("pals", "Most Pals owned", p["name"], p["pals"], f"{p['pals']} Pals")
        beat("species", "Biggest Paldeck", p["name"], p.get("species", 0), f"{p.get('species', 0)} species")
    order = [f"lv{m}" for m in MILESTONES] + [k for k, _ in FIRSTS]
    return {"firsts": sorted(firsts.values(), key=lambda r: order.index(r["id"]) if r["id"] in order else 99),
            "best": list(best.values())}


HISTORY_MAX = 3000


def update_history(path, players, when):
    """Append a point per run when someone's level or XP changed, or at least once an hour."""
    h = json.loads(path.read_text("utf-8")) if path.exists() else {"points": []}
    pts = h["points"]
    now = {p["name"]: [p["level"], p["exp"]] for p in players}
    last = pts[-1] if pts else None
    stale = not last or (datetime.fromisoformat(when) - datetime.fromisoformat(last["t"])).total_seconds() >= 3600
    if not last or last["p"] != now or stale:
        if not last or last["t"] != when:
            pts.append({"t": when, "p": now})
    h["points"] = pts[-HISTORY_MAX:]
    path.write_text(json.dumps(h, ensure_ascii=False, separators=(",", ":")) + "\n", "utf-8")


def server_name(path):
    m = re.search(r'[(,]ServerName="([^"]*)"', Path(path).read_text("utf-8", errors="replace"))
    return m[1] if m else "Palworld server"


def build(world_dir, ini, previous):
    level = world_dir / "Level.sav"
    saved = datetime.fromtimestamp(level.stat().st_mtime, timezone.utc)
    world = val(load_sav(level)["worldSaveData"])
    clock = val(world["GameTimeSaveData"])
    real = val(clock["RealDateTimeTicks"])
    recently_saved = (datetime.now(timezone.utc) - saved).total_seconds() < SAVED_RECENTLY

    people, pals = {}, collections.defaultdict(list)
    for uid, sp in characters(world):
        if val(sp.get("IsPlayer", False)):
            people[uid] = sp
        elif (owner := sp.get("OwnerPlayerUId")) is not None:
            cid = str(val(sp.get("CharacterID", "Unknown")))
            pals[str(val(owner))].append({
                "name": pal_name(cid), "id": re.sub(r"^boss_", "", cid, flags=re.I), "level": int(num(sp, "Level", 1)),
                "hp": int(num(sp, "Talent_HP")), "atk": int(num(sp, "Talent_Shot")), "def": int(num(sp, "Talent_Defense")),
                "lucky": bool(val(sp.get("IsRarePal", False))), "alpha": cid.upper().startswith("BOSS_")})
    names = {u: str(val(sp.get("NickName", "Unknown"))) for u, sp in people.items()}
    teams = guilds(world, names)

    players = []
    for uid, sp in people.items():
        team = next((g for g in teams if uid in g["last_online"]), None)
        away = (real - team["last_online"][uid]) / TICKS if team else None
        active = away is not None and away < 60
        owned = sorted(pals[uid], key=lambda p: -p["level"])
        players.append({
            "name": names[uid], "level": int(num(sp, "Level", 1)), "exp": int(num(sp, "Exp")),
            "guild": team["name"] if team else None, "online": active and recently_saved,
            "lastSeen": datetime.fromtimestamp(saved.timestamp() - max(away, 0), timezone.utc).isoformat(timespec="seconds")
            if away is not None else None,
"pals": len(owned), "bestIv": best_iv(owned), "lucky": sum(p["lucky"] for p in owned),
            "luckyDeck": sorted({PALDECK[x["id"].lower()] for x in owned if x["lucky"] and x["id"].lower() in PALDECK}), "alphas": sum(p["alpha"] for p in owned), "topPals": [{k: v for k, v in x.items() if k not in ("hp", "atk", "def")} for x in owned[:6]],
            **records(world_dir / "Players" / (uid.replace("-", "").upper() + ".sav"))})
    players.sort(key=lambda p: (-p["level"], -p["exp"], p["name"].lower()))
    return {
        "savedAt": saved.isoformat(timespec="seconds"), "clock": real,
        "day": int(val(clock["GameDateTimeTicks"]) // (864 * 10**9)) + 1,
        "server": server_name(ini), "players": players,
        "feed": feed(previous, players, saved.isoformat(timespec="seconds")),
        "records": records_wall(previous, players, saved.isoformat(timespec="seconds")),
        "guilds": [{"name": g["name"], "members": sorted(names[u] for u in g["last_online"])} for g in teams if g["last_online"]],
    }


def sftp(batch):
    e = os.environ
    cmd = ["sftp", "-q", "-b", "-", "-i", e["SFTP_KEY"], "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
    if e.get("SFTP_KNOWN_HOSTS"):
        cmd += ["-o", f"UserKnownHostsFile={e['SFTP_KNOWN_HOSTS']}", "-o", "StrictHostKeyChecking=yes"]
    cmd += ["-P", e.get("SFTP_PORT", "2022"), f"{e['SFTP_USER']}@{e['SFTP_HOST']}"]
    r = subprocess.run(cmd, input=batch, text=True, capture_output=True, timeout=180)
    if r.returncode:
        raise RuntimeError(f"SFTP failed: {r.stderr.strip()[-300:]}")


def download(tmp):
    """Read-only: fetches the config, then the active world without its backups."""
    cfg = "Pal/Saved/Config/LinuxServer"
    t = tmp.as_posix()
    sftp(f'get {cfg}/GameUserSettings.ini "{t}/gus.ini"\nget {cfg}/PalWorldSettings.ini "{t}/pal.ini"\n')
    wid = re.search(r"^DedicatedServerName=(\w+)", (tmp / "gus.ini").read_text("utf-8", errors="replace"), re.M)[1]
    (tmp / "Players").mkdir()
    w = f"Pal/Saved/SaveGames/0/{wid}"
    sftp(f'get -p {w}/Level.sav "{t}/Level.sav"\n-get -p {w}/Players/*.sav "{t}/Players/"\n')
    return tmp, tmp / "pal.ini"


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--local", type=Path)
    a.add_argument("--ini", type=Path)
    a.add_argument("--out", type=Path, default=OUT)
    a = a.parse_args()
    previous = json.loads(a.out.read_text("utf-8")) if a.out.exists() else {}
    with tempfile.TemporaryDirectory() as t:
        world, ini = (a.local, a.ini) if a.local else download(Path(t))
        stats = build(world, ini, previous)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    update_history(a.out.parent / "history.json", stats["players"], stats["savedAt"])
    a.out.write_text(json.dumps(stats, ensure_ascii=False, indent=1) + "\n", "utf-8")
    print(f"day {stats['day']}, {len(stats['players'])} player(s), saved {stats['savedAt']}")


if __name__ == "__main__":
    sys.exit(main())
