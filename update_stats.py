# update_stats.py
"""Collecteur quotidien des stats NHL -> nhl_stats.json
Lancé par une tâche planifiée Windows chaque matin."""

import json
import re
import unicodedata
from datetime import datetime, timezone, date

import requests
import urllib3
import config
import seasons

VERIFY_SSL = config.get("VERIFY_SSL", "true").lower() == "true"

if not VERIFY_SSL:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# La saison n'est plus figée dans le code : elle est lue dans le manifeste
# `seasons.json` (source de vérité, modifiée par season_admin.py `open`).
SEASON = seasons.current_season()
GAME_TYPE = 2  # 2 = saison régulière
OUT_FILE = "nhl_stats.json"
TIMEOUT = 30

STATS_BASE = "https://api.nhle.com/stats/rest/en"


def make_slug(full_name: str) -> str:
    """McDavid, Connor / 'Connor McDavid' -> 'connor-mcdavid'."""
    s = unicodedata.normalize("NFKD", full_name)
    s = s.encode("ascii", "ignore").decode("ascii")  # retire accents
    s = s.lower().strip()
    s = re.sub(r"[.']", "", s)          # enlève points/apostrophes
    s = re.sub(r"[^a-z0-9]+", "-", s)   # tout le reste -> tiret
    return s.strip("-")

def calc_age(birth_date_str):
    """'1997-01-13' -> âge en années aujourd'hui."""
    if not birth_date_str:
        return None
    try:
        y, m, d = map(int, birth_date_str.split("-"))
        born = date(y, m, d)
        today = date.today()
        return today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    except (ValueError, AttributeError):
        return None
    
def current_team(team_abbrevs: str) -> str:
    """'ANA,CGY' -> 'CGY' (dernière = équipe actuelle)."""
    if not team_abbrevs:
        return None
    return team_abbrevs.split(",")[-1].strip()

def fetch_all(endpoint: str, sort_prop: str) -> list:
    """Pagine un endpoint stats NHL (limit 100 par page)."""
    results = []
    start = 0
    limit = 100
    while True:
        params = {
            "isAggregate": "false",
            "isGame": "false",
            # playerId (unique) en clé secondaire : rend l'ordre STABLE entre
            # les pages. Sans ça, les joueurs à égalité sur `sort_prop` (ex.
            # points) peuvent basculer d'une page à l'autre et être renvoyés
            # deux fois (doublons) — ou sautés (oublis).
            "sort": json.dumps([
                {"property": sort_prop, "direction": "DESC"},
                {"property": "playerId", "direction": "ASC"},
            ], separators=(",", ":")),  # JSON compact : sinon 400 (SORT)
            "start": start,
            "limit": limit,
            # Forme « canonique » exigée par l'API depuis déc. 2026 (sinon 400
            # « Unsupported request (SEASON / CANONICAL_ORDER) ») : gameTypeId
            # d'abord, puis la saison sous forme d'intervalle <= / >=.
            "cayenneExp": (f"gameTypeId={GAME_TYPE} and seasonId<={SEASON}"
                           f" and seasonId>={SEASON}"),
        }
        # Ajout du paramètre verify=VERIFY_SSL ici
        r = requests.get(f"{STATS_BASE}/{endpoint}", params=params, timeout=TIMEOUT, verify=VERIFY_SSL)
        r.raise_for_status()
        payload = r.json()
        data = payload.get("data", [])
        results.extend(data)
        total = payload.get("total", 0)
        start += limit
        if start >= total or not data:
            break
    return results

def collect_skaters() -> list:
    summary = fetch_all("skater/summary", "points")
    realtime = fetch_all("skater/realtime", "hits")
    bios = fetch_all("skater/bios", "points")

    rt = {r["playerId"]: r for r in realtime}
    bio = {b["playerId"]: b for b in bios}

    out = []
    for p in summary:
        pid = p.get("playerId")
        extra = rt.get(pid, {})
        binfo = bio.get(pid, {})
        name = p.get("skaterFullName", "")
        out.append({
            "playerId": pid,
            "name": name,
            "puckpedia_slug": make_slug(name),
            "type": "skater",
            "team": current_team(p.get("teamAbbrevs")),
            "teams_all": p.get("teamAbbrevs"),
            "position": p.get("positionCode"),
            "age": calc_age(binfo.get("birthDate")),
            "gp": p.get("gamesPlayed"),
            "goals": p.get("goals"),
            "assists": p.get("assists"),
            "points": p.get("points"),
            "plus_minus": p.get("plusMinus"),
            "pim": p.get("penaltyMinutes"),
            "ppp": p.get("ppPoints"),
            "sog": p.get("shots"),
            "hits": extra.get("hits"),
        })
    return out

def collect_goalies() -> list:
    rows = fetch_all("goalie/summary", "wins")
    bios = fetch_all("goalie/bios", "wins")
    bio = {b["playerId"]: b for b in bios}

    out = []
    for g in rows:
        pid = g.get("playerId")
        binfo = bio.get(pid, {})
        name = g.get("goalieFullName", "")
        out.append({
            "playerId": pid,
            "name": name,
            "puckpedia_slug": make_slug(name),
            "type": "goalie",
            "team": current_team(g.get("teamAbbrevs")),
            "teams_all": g.get("teamAbbrevs"),
            "position": "G",
            "age": calc_age(binfo.get("birthDate")),
            "gp": g.get("gamesPlayed"),
            "wins": g.get("wins"),
            "losses": g.get("losses"),
            "ot_losses": g.get("otLosses"),
            "gaa": g.get("goalsAgainstAverage"),
            "sv_pct": g.get("savePct"),
            "shutouts": g.get("shutouts"),
            "saves": g.get("saves"),
        })
    return out

def main():
    print(f"[{datetime.now():%Y-%m-%d %H:%M}] Collecte stats NHL...")
    skaters = collect_skaters()
    print(f"  patineurs: {len(skaters)}")
    goalies = collect_goalies()
    print(f"  gardiens : {len(goalies)}")

    # Dédoublonnage défensif par playerId (ceinture + bretelles au cas où
    # l'API renverrait tout de même un doublon), en conservant l'ordre.
    players = []
    seen = set()
    for p in skaters + goalies:
        pid = p.get("playerId")
        if pid in seen:
            continue
        seen.add(pid)
        players.append(p)
    n_dupes = (len(skaters) + len(goalies)) - len(players)
    if n_dupes:
        print(f"  doublons ignorés : {n_dupes}")

    db = {
        "season": SEASON,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "players": players,
    }
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=2)
    print(f"  -> {OUT_FILE} écrit ({len(db['players'])} joueurs)")


if __name__ == "__main__":
    main()