"""Pick'em logic with no Discord in it: ESPN parsing, SQLite store, scoring, standings, recap.

Leagues live in LEAGUES; NFL is on. To add NBA/NHL/college later, add an entry (ESPN path + how a "round" is chosen) and
a schedule rule in the cog. Everything is keyed by (league, season, seasontype, week) so leagues never mix.
"""
import json
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone

ESPN = "https://site.api.espn.com/apis/site/v2/sports/%s/scoreboard"
LEAGUES = {
    "nfl": {"path": "football/nfl", "name": "NFL", "emoji": "🏈"},
    # later: "cfb": {"path": "football/college-football", ...}, "nba": {"path": "basketball/nba", ...},
    #        "nhl": {"path": "hockey/nhl", ...}  (NBA/NHL have no weeks: use dates=YYYYMMDD-YYYYMMDD ranges)
}
VOID_STATES = ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_CANCELLED", "STATUS_SUSPENDED", "STATUS_FORFEIT")


def fetch(league="nfl", week=None, seasontype=None, year=None, timeout=20):
    url = ESPN % LEAGUES[league]["path"]
    q = []
    if week is not None:
        q.append("week=%d" % week)
    if seasontype is not None:
        q.append("seasontype=%d" % seasontype)
    if year is not None:
        q.append("dates=%d" % year)
    if q:
        url += "?" + "&".join(q)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Red pickem)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def ts(iso):
    iso = iso.replace("Z", "+00:00")
    if len(iso) == 22:          # 2026-11-22T18:00+00:00 (no seconds)
        iso = iso[:16] + ":00" + iso[16:]
    return int(datetime.fromisoformat(iso).timestamp())


def parse(board, league="nfl"):
    """ESPN scoreboard JSON -> (round info, list of game dicts)."""
    season = board.get("season") or {}
    wk = (board.get("week") or {}).get("number")
    info = {"league": league, "season": season.get("year"), "seasontype": season.get("type"), "week": wk,
            "bye": [t.get("abbreviation") for t in (board.get("week") or {}).get("teamsOnBye", [])]}
    games = []
    for e in board.get("events", []):
        c = e["competitions"][0]
        side = {x["homeAway"]: x for x in c["competitors"]}
        h, a = side.get("home"), side.get("away")
        if not h or not a:
            continue
        st = e["status"]["type"]
        state = st.get("state")            # pre / in / post
        name = st.get("name", "")
        winner = ""
        if name in VOID_STATES:
            winner = "VOID"
        elif state == "post" and st.get("completed"):
            hs, as_ = int(h.get("score") or 0), int(a.get("score") or 0)
            winner = "TIE" if hs == as_ else (h["team"]["abbreviation"] if hs > as_ else a["team"]["abbreviation"])
        odds = (c.get("odds") or [{}])[0].get("details", "") if c.get("odds") else ""
        games.append({
            "game_id": str(e["id"]), "start": ts(e["date"]), "state": state, "status": name,
            "detail": st.get("shortDetail", ""),
            "home": h["team"]["abbreviation"], "away": a["team"]["abbreviation"],
            "home_name": h["team"].get("shortDisplayName") or h["team"]["abbreviation"],
            "away_name": a["team"].get("shortDisplayName") or a["team"]["abbreviation"],
            "home_score": int(h.get("score") or 0), "away_score": int(a.get("score") or 0),
            "winner": winner, "odds": odds,
        })
    games.sort(key=lambda g: (g["start"], g["game_id"]))
    return info, games


SCHEMA = """
CREATE TABLE IF NOT EXISTS games (game_id TEXT PRIMARY KEY, league TEXT, season INT, seasontype INT, week INT,
  start INT, state TEXT, status TEXT, detail TEXT, home TEXT, away TEXT, home_name TEXT, away_name TEXT,
  home_score INT, away_score INT, winner TEXT DEFAULT '', odds TEXT DEFAULT '',
  message_id INT DEFAULT 0, locked INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS picks (game_id TEXT, user_id INT, team TEXT, at INT, PRIMARY KEY (game_id, user_id));
CREATE TABLE IF NOT EXISTS rounds (league TEXT, season INT, seasontype INT, week INT, posted INT DEFAULT 0,
  recap INT DEFAULT 0, PRIMARY KEY (league, season, seasontype, week));
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    # ---- games ----
    def upsert_games(self, info, games):
        """Insert new games / refresh scores, status and kickoff of known ones. Returns ids whose winner just got set."""
        settled = []
        for g in games:
            row = self.db.execute("SELECT winner FROM games WHERE game_id=?", (g["game_id"],)).fetchone()
            if row is None:
                self.db.execute(
                    "INSERT INTO games (game_id, league, season, seasontype, week, start, state, status, detail, home, away,"
                    " home_name, away_name, home_score, away_score, winner, odds) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (g["game_id"], info["league"], info["season"], info["seasontype"], info["week"], g["start"], g["state"],
                     g["status"], g["detail"], g["home"], g["away"], g["home_name"], g["away_name"], g["home_score"],
                     g["away_score"], g["winner"], g["odds"]))
                if g["winner"]:
                    settled.append(g["game_id"])
            else:
                self.db.execute(
                    "UPDATE games SET start=?, state=?, status=?, detail=?, home_score=?, away_score=?, winner=?,"
                    " odds=CASE WHEN ?<>'' THEN ? ELSE odds END WHERE game_id=?",
                    (g["start"], g["state"], g["status"], g["detail"], g["home_score"], g["away_score"], g["winner"],
                     g["odds"], g["odds"], g["game_id"]))
                if g["winner"] and not row["winner"]:
                    settled.append(g["game_id"])
        self.db.commit()
        return settled

    def game(self, gid):
        return self.db.execute("SELECT * FROM games WHERE game_id=?", (gid,)).fetchone()

    def round_games(self, league, season, seasontype, week):
        return self.db.execute("SELECT * FROM games WHERE league=? AND season=? AND seasontype=? AND week=? ORDER BY start, game_id",
                               (league, season, seasontype, week)).fetchall()

    def void_unfinished(self, league, season, seasontype, week):
        self.db.execute("UPDATE games SET winner='VOID' WHERE league=? AND season=? AND seasontype=? AND week=? AND winner=''",
                        (league, season, seasontype, week))
        self.db.commit()

    def set_message(self, gids, mid):
        self.db.executemany("UPDATE games SET message_id=? WHERE game_id=?", [(mid, g) for g in gids])
        self.db.commit()

    def set_locked(self, gid):
        self.db.execute("UPDATE games SET locked=1 WHERE game_id=?", (gid,))
        self.db.commit()

    # ---- rounds ----
    def round(self, league, season, seasontype, week):
        r = self.db.execute("SELECT * FROM rounds WHERE league=? AND season=? AND seasontype=? AND week=?",
                            (league, season, seasontype, week)).fetchone()
        return dict(r) if r else {"posted": 0, "recap": 0}

    def mark_round(self, league, season, seasontype, week, **kw):
        self.db.execute("INSERT OR IGNORE INTO rounds (league, season, seasontype, week) VALUES (?,?,?,?)",
                        (league, season, seasontype, week))
        for k, v in kw.items():
            assert k in ("posted", "recap")
            self.db.execute("UPDATE rounds SET %s=? WHERE league=? AND season=? AND seasontype=? AND week=?" % k,
                            (v, league, season, seasontype, week))
        self.db.commit()

    def open_rounds(self):
        """Rounds that were posted but have no recap yet."""
        return [dict(r) for r in self.db.execute("SELECT * FROM rounds WHERE posted>0 AND recap=0")]

    # ---- picks ----
    def pick(self, gid, user_id, team, now=None):
        """Store/replace a pick. Returns (ok, reason)."""
        g = self.game(gid)
        now = now or time.time()
        if g is None:
            return False, "That game isn't in the pool."
        if g["locked"] or now >= g["start"] or g["state"] != "pre":
            return False, "Too late, that game already kicked off. Picks lock at kickoff."
        if team not in (g["home"], g["away"]):
            return False, "That team isn't in this game."
        self.db.execute("INSERT INTO picks (game_id, user_id, team, at) VALUES (?,?,?,?) "
                        "ON CONFLICT(game_id, user_id) DO UPDATE SET team=excluded.team, at=excluded.at",
                        (gid, user_id, team, int(now)))
        self.db.commit()
        return True, ""

    def picks_for(self, gid):
        return self.db.execute("SELECT * FROM picks WHERE game_id=?", (gid,)).fetchall()

    def user_picks(self, user_id, gids):
        if not gids:
            return {}
        q = "SELECT game_id, team FROM picks WHERE user_id=? AND game_id IN (%s)" % ",".join("?" * len(gids))
        return {r["game_id"]: r["team"] for r in self.db.execute(q, (user_id, *gids))}

    # ---- scoring ----
    def graded(self, league, season, where="", args=()):
        """All picks on settled games (winner = team abbr; TIE/VOID give no points and don't break streaks)."""
        q = ("SELECT p.user_id, p.team, p.at, g.* FROM picks p JOIN games g ON g.game_id=p.game_id "
             "WHERE g.league=? AND g.season=? AND g.winner<>'' " + where + " ORDER BY g.start, g.game_id")
        return self.db.execute(q, (league, season, *args)).fetchall()


def week_scores(rows):
    """rows from Store.graded for one week -> {user: {'pts', 'picks', 'decided'}}"""
    out = {}
    for r in rows:
        u = out.setdefault(r["user_id"], {"pts": 0, "picks": 0, "decided": 0})
        u["picks"] += 1
        if r["winner"] in ("TIE", "VOID"):
            continue
        u["decided"] += 1
        if r["team"] == r["winner"]:
            u["pts"] += 1
    return out


def season_table(rows):
    """rows from Store.graded for a whole season -> sorted list of dicts with pts, record, streak, best streak, weeks won."""
    users = {}
    weeks = {}
    for r in rows:
        u = users.setdefault(r["user_id"], {"user_id": r["user_id"], "pts": 0, "wrong": 0, "streak": 0, "best": 0})
        key = (r["seasontype"], r["week"])
        weeks.setdefault(key, []).append(r)
        if r["winner"] in ("TIE", "VOID"):
            continue
        if r["team"] == r["winner"]:
            u["pts"] += 1
            u["streak"] = u["streak"] + 1 if u["streak"] >= 0 else 1
        else:
            u["wrong"] += 1
            u["streak"] = u["streak"] - 1 if u["streak"] <= 0 else -1
        u["best"] = max(u["best"], u["streak"])
    for key, wr in weeks.items():
        sc = week_scores(wr)
        if not sc:
            continue
        top = max(v["pts"] for v in sc.values())
        if top <= 0:
            continue
        for uid, v in sc.items():
            if v["pts"] == top:
                users[uid]["weeks_won"] = users[uid].get("weeks_won", 0) + 1
    table = sorted(users.values(), key=lambda u: (-u["pts"], u["wrong"], -u["best"]))
    for u in table:
        u.setdefault("weeks_won", 0)
    return table


def worst_pick(rows, protect=()):
    """The pick of the week to roast. Score = margin lost by + 3 per person who picked the other side (going against the
    crowd and losing hurts more). Users in `protect` are never chosen. Returns dict or None."""
    crowd = {}
    for r in rows:
        crowd.setdefault(r["game_id"], {}).setdefault(r["team"], 0)
        crowd[r["game_id"]][r["team"]] += 1
    best = None
    for r in rows:
        if r["winner"] in ("TIE", "VOID", "") or r["team"] == r["winner"] or r["user_id"] in protect:
            continue
        margin = abs(r["home_score"] - r["away_score"])
        others = crowd[r["game_id"]].get(r["winner"], 0)
        alone = crowd[r["game_id"]].get(r["team"], 0)
        score = margin + 3 * others - (alone - 1)
        cand = {"user_id": r["user_id"], "team": r["team"], "winner": r["winner"], "margin": margin,
                "others": others, "alone": alone, "score": score, "game": dict(r)}
        if best is None or score > best["score"]:
            best = cand
    return best


ROASTS = [
    "{who} took the {team} and watched them lose by {margin}. Bold. Wrong, but bold.",
    "{who} picked the {team}. The {team} did not pick {who} back (lost by {margin}).",
    "{who} rode the {team} straight into a {margin}-point loss. Respect the commitment, question everything else.",
    "Somewhere {who} is still explaining why the {team} were the smart pick. They lost by {margin}.",
    "{who} went {team} while {others} of you said otherwise. The group chat was right this time ({margin}-point loss).",
]


def roast_line(w, mention, seed=0):
    if not w:
        return ""
    team = w["game"]["home_name"] if w["team"] == w["game"]["home"] else w["game"]["away_name"]
    lines = ROASTS if w["others"] else [x for x in ROASTS if "{others}" not in x]
    return lines[seed % len(lines)].format(who=mention, team=team, margin=w["margin"], others=w["others"])


def utcnow():
    return datetime.now(timezone.utc)
