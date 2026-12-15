# -*- coding: utf-8 -*-
"""
build_weekly_report.py - run the report queries and write a static site into ./site

Pages written:
    site/index.html        matchup history for the current week
    site/scores.html       all scores from the latest completed week
    site/parlays.html      parlay hits and misses for the current season
    site/halloffame.html   league champions, playoff history, all-time records

Usage:
    export DATABASE_URL="postgresql://user:pass@host:5432/postgres"
    python build_weekly_report.py

Requires: pandas, sqlalchemy, psycopg2-binary

File layout (top to bottom):
    1. SQL queries and the fetch functions that run them
    2. Page rendering: the Page dataclass, page definitions and main()
    3. Front-end assets embedded as strings: HTML shell, CSS, and the
       JavaScript that renders each page in the browser
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()

import pandas as pd
from sqlalchemy import create_engine, text

LEAGUE = "Mercy Fantasy"
OUTPUT_DIR = Path("site")


# ----------------------------------------------------------------------
# Weekly pages: matchups, parlays, scores
# ----------------------------------------------------------------------

# Current week's matchups with each pair's lifetime record and extreme games.
MATCHUP_SQL = text('''
Select S.*,
HS.Season as Season_S, HS.Week as Week_S, HS.winningmanager as WinningManager_S, HS.winningpoints as WinningPoints_S,
HS.losingmanager as LosingManager_S, HS.Losingpoints as LosingPoints_S,
HL.Season as Season_L, HL.Week as Week_L, HL.winningmanager as WinningManager_L, HL.winningpoints as WinningPoints_L,
HL.losingmanager as LosingManager_L, HL.Losingpoints as LosingPoints_L
From (
Select M.Season, M.Week, M.projectedwinningmanager, M.projectedlosingmanager, COALESCE(R.Wins, RFallBack.Losses, 0) as LifetimeWins, COALESCE(R.Losses, RFallBack.Wins, 0) as LifetimeLosses, COALESCE(Min(H.pointdiff), 0) as SmallestPointDifferential, COALESCE(Max(H.pointdiff), 0) as LargestPointDifferential
from vw_currentmatchup M
Left Join lifetimerecord R On M.projectedwinningmanager = R.winningmanager and M.projectedlosingmanager = R.losingmanager
Left Join lifetimerecord RFallBack On M.projectedwinningmanager = RFallBack.losingmanager and M.projectedlosingmanager = RFallBack.winningmanager
Left Join matchuphistory H On (M.projectedwinningmanager = H.winningmanager or M.projectedwinningmanager = H.losingmanager) and (M.projectedlosingmanager = H.losingmanager or M.projectedlosingmanager = H.winningmanager)
Group By M.Season, M.Week, M.projectedwinningmanager, M.projectedlosingmanager, COALESCE(R.Wins, RFallBack.Losses, 0), COALESCE(R.Losses, RFallBack.Wins, 0)
) S
Left Join matchuphistory HL On S.LargestPointDifferential = HL.pointdiff and (S.projectedwinningmanager = HL.winningmanager or S.projectedwinningmanager = HL.losingmanager) and (S.projectedlosingmanager = HL.losingmanager or s.projectedlosingmanager = HL.winningmanager)
Left Join matchuphistory HS On S.SmallestPointDifferential = HS.pointdiff and (S.projectedwinningmanager = HS.winningmanager or S.projectedwinningmanager = HS.losingmanager) and (S.projectedlosingmanager = HS.losingmanager or s.projectedlosingmanager = HS.winningmanager)
''')

# Every past game, used to list all meetings between a pair.
HISTORY_SQL = text('''
Select season, week, winningmanager, winningpoints, losingmanager, losingpoints, pointdiff
From matchuphistory
Order By season, week
''')

# Parlay hits and misses per manager for the current season.
PARLAY_SQL = text('''
Select manager,
sum(case when hit = 'Y' then 1 else 0 end) as parlay_hits,
sum(case when hit = 'N' then 1 else 0 end) as parlay_misses
From transactions.parlays
Where season = (Select season from vw_current_season)
Group By manager
Order By parlay_hits desc
''')

# Individual parlay bets for the current season.
PARLAY_BETS_SQL = text('''
Select season, week, manager, bet, hit
From transactions.parlays
Where season = (Select season from vw_current_season)
Order By week, manager
''')

# Scores for the most recent completed week.
WEEKLY_SCORES_SQL = text('''
WITH current_week AS (
    SELECT season, week
    FROM manager_info.currentmatchup
    ORDER BY season DESC, week DESC
    LIMIT 1
), latest_complete AS (
    SELECT m.season, m.week
    FROM manager_info.matchups m, current_week c
    WHERE (m.season, m.week) < (c.season, c.week)
    GROUP BY m.season, m.week
    ORDER BY m.season DESC, m.week DESC
    LIMIT 1
)
SELECT m.season, m.week, m.manager_nickname, m.team_name, m.points
FROM manager_info.matchups m
JOIN latest_complete w USING (season, week)
ORDER BY m.points DESC, m.manager_nickname
''')


# ----------------------------------------------------------------------
# League Lore (Hall of Fame)
# ----------------------------------------------------------------------

CHAMPIONS_SQL = text('''
Select season, propername, team_name
From league_winners
Order By season desc
''')

CHAMPIONSHIP_GAMES_SQL = text('''
Select 
  w.season,
  w.week,
  w.propername as winning_manager,
  w.team_name as winning_team,
  w.points as winning_points,
  l.propername as losing_manager,
  l.team_name as losing_team,
  l.points as losing_points
From finals_playoff_matchups w
Join finals_playoff_matchups l 
  on w.season = l.season 
  and w.week = l.week 
  and w.winner = 'true' 
  and l.winner = 'false'
Order By w.season desc, w.week
''')

FIRST_ROUND_BYES_SQL = text('''
Select season, propername, wins, losses, points_for, rank
From first_round_playoff_byes
Where rank = 1
Order By season desc
''')

PLAYOFF_PARTICIPANTS_SQL = text('''
Select season, propername, wins, losses, points_for, rank
From playoff_participants
Order By season, rank
''')

ALL_TIME_RECORDS_SQL = text('''
Select propername, wins, losses, matchups, win_percentage
From alltime_record
Order By wins desc
''')

PLAYOFF_RECORDS_SQL = text('''
With playoff_records as (
  Select mm.propername, sum(case when winner = 'true' then 1 else 0 end) as wins, sum(case when winner = 'false' then 1 else 0 end) as losses
From playoffs_matchups pm 
Left join manager_map mm on pm.manager_guid = mm.manager_guid
Group by mm.propername
), playoff_appearances as (
  Select propername, count(distinct season) as appearances
  From playoff_participants
  Group By propername
), championships as (
  Select propername, count(*) as championships
  From league_winners
  Group By propername
)
Select 
  mp.propername as propername,
  coalesce(p.wins, 0) as wins,
  coalesce(p.losses, 0) as losses,
  coalesce(a.appearances, 0) as appearances,
  coalesce(c.championships, 0) as championships
From all_managers mp 
Left Join playoff_records p on mp.propername = p.propername
Full Join playoff_appearances a on p.propername = a.propername
Full Join championships c on coalesce(p.propername, a.propername) = c.propername
Order By championships desc, wins desc, losses
''')

BIGGEST_PLAYER_GAME_SQL = text('''
Select r.season, r.week, mm.propername as manager, r.player_name, r.played_position, 
       r.points, r.team_name, 
       mm_opp.propername as opponent, 
       mopp.team_name as opponent_name,
       Case When mo.points > mopp.points then mm.propername else mm_opp.propername end as week_winner
From player_info.detailed_roster r
Join manager_map mm on r.manager_guid = mm.manager_guid
Left Join manager_info.matchups mo on mo.team_key = r.team_key and r.week = mo.week and r.season = mo.season
Left Join manager_info.matchups mopp on r.week = mopp.week and r.season = mopp.season and mo.matchup_id = mopp.matchup_id and mopp.team_key <> r.team_key
Left join manager_map mm_opp on mopp.manager_guid = mm_opp.manager_guid
Where r.played_position NOT IN ('BN', 'IR')
Order By r.points DESC
Limit 15
''')

BEST_PLAYER_SEASON_SQL = text('''
Select r.season, mm.propername as manager, r.player_name, r.played_position, 
       ROUND(SUM(r.points)::numeric, 2) as total_points,
       COUNT(*) as games_played
From player_info.detailed_roster r
Join manager_map mm on r.manager_guid = mm.manager_guid
Where r.played_position NOT IN ('BN', 'IR', 'K', 'DEF')
  AND r.points > 0
Group By r.season, mm.propername, r.player_name, r.played_position
Order By total_points DESC
Limit 10
''')

# The highest and lowest single-game team scores differ only in sort direction.
# ROW_NUMBER keeps one row per team per week.
_TEAM_GAMES_SQL = '''
Select season, week, manager, team_name, points
From (
  Select m.season, m.week, mm.propername as manager, m.team_name, m.points,
         ROW_NUMBER() OVER (PARTITION BY m.season, m.week, m.team_name ORDER BY m.points DESC) as rn
  From manager_info.matchups m
  Join manager_map mm ON m.manager_nickname = mm.manager_nickname
) t
Where rn = 1
Order By points {direction}
Limit 5
'''

TOP_TEAM_GAMES_SQL = text(_TEAM_GAMES_SQL.format(direction="DESC"))
BOTTOM_TEAM_GAMES_SQL = text(_TEAM_GAMES_SQL.format(direction="ASC"))

IRON_MAN_SQL = text('''
Select mm.propername as manager, r.player_name, r.played_position,
       COUNT(*) as games_started,
       COUNT(DISTINCT r.season || '-' || r.week) as unique_weeks,
       MIN(r.season) as first_season,
       MAX(r.season) as last_season
From player_info.detailed_roster r
Join manager_map mm ON r.manager_guid = mm.manager_guid
Where r.played_position NOT IN ('BN', 'IR', 'K', 'DEF')
  AND r.points > 0
Group By mm.propername, r.player_name, r.played_position
Order By games_started DESC
Limit 10
''')

PLAYER_LOYALTY_SQL = text('''
Select mm.propername as manager, r.player_name, r.played_position,
       COUNT(DISTINCT r.season) as seasons,
       COUNT(*) as total_games,
       ROUND(SUM(r.points)::numeric, 2) as total_points,
       ROUND(AVG(r.points)::numeric, 2) as avg_points,
       MIN(r.season) as first_season,
       MAX(r.season) as last_season
From player_info.detailed_roster r
Join manager_map mm ON r.manager_guid = mm.manager_guid
Where r.played_position NOT IN ('BN', 'IR', 'K', 'DEF')
  AND r.points > 0
Group By mm.propername, r.player_name, r.played_position
Having COUNT(DISTINCT r.season) >= 2
Order By seasons DESC, total_points DESC
Limit 20
''')


# (matchuphistory column, alias suffix) for each detail shown about an extreme game.
WEEKLY_EXTREME_FIELDS = [
    ("winningmanager", "winner"),
    ("losingmanager", "loser"),
    ("winningpoints", "wp"),
    ("losingpoints", "lp"),
]


def _weekly_extreme_column(aggregate, matchuphistory_column, alias):
    """One MAX(CASE ...) column of the per-week extremes query.

    `aggregate` is MAX (biggest blowout) or MIN (closest game); the column picks
    `matchuphistory_column` from the game whose point difference matches it.
    """
    return (
        f"MAX(CASE WHEN mh.pointdiff = (SELECT {aggregate}(pointdiff) FROM matchuphistory mh2 "
        f"WHERE mh2.season = mh.season AND mh2.week = mh.week) \n"
        f"             THEN mh.{matchuphistory_column} END) as {alias}"
    )


def _weekly_extremes_sql():
    """Per season/week: the biggest blowout (bb_*) and the closest game (cg_*)."""
    blowout = [_weekly_extreme_column("MAX", col, f"bb_{alias}") for col, alias in WEEKLY_EXTREME_FIELDS]
    closest = [_weekly_extreme_column("MIN", col, f"cg_{alias}") for col, alias in WEEKLY_EXTREME_FIELDS]
    columns = (
        ["MAX(mh.pointdiff) as biggest_blowout_diff"] + blowout
        + ["MIN(mh.pointdiff) as closest_diff"] + closest
    )
    return (
        "\nSelect mh.season, mh.week,\n       "
        + ",\n       ".join(columns)
        + "\nFrom matchuphistory mh\nGroup By mh.season, mh.week\nOrder By mh.season desc, mh.week desc\n"
    )


WEEKLY_EXTREMES_SQL = text(_weekly_extremes_sql())

ALL_TIME_EXTREMES_SQL = text('''
Select 'biggest_blowout' as type,
       mh.season, mh.week, mh.winningmanager, mh.losingmanager,
       mh.winningpoints, mh.losingpoints, mh.pointdiff
From matchuphistory mh
Where mh.pointdiff = (SELECT MAX(pointdiff) FROM matchuphistory)

UNION ALL

Select 'closest_game' as type,
       mh.season, mh.week, mh.winningmanager, mh.losingmanager,
       mh.winningpoints, mh.losingpoints, mh.pointdiff
From matchuphistory mh
Where mh.pointdiff = (SELECT MIN(pointdiff) FROM matchuphistory WHERE pointdiff > 0)
''')

RIVALRY_TROPHIES_SQL = text('''
Select lr.winningmanager, lr.losingmanager, lr.wins, lr.losses,
       (lr.wins + lr.losses) as total_games,
       ROUND(lr.wins::numeric / (lr.wins + lr.losses) * 100, 1) as win_pct
From lifetimerecord lr
Where lr.wins + lr.losses >= 4
Order By (lr.wins + lr.losses) DESC, win_pct DESC
Limit 20
''')

SEASON_STANDINGS_SQL = text('''
Select h.season, h.propername as manager, h.wins, h.losses, h.points_for, h.rank
From historical_standings h
Order By h.season, h.rank
''')


# ----------------------------------------------------------------------
# Fetching
# ----------------------------------------------------------------------

def run_query(conn, sql):
    """Run `sql` and return the rows as a list of JSON-ready dicts."""
    return json.loads(pd.read_sql(sql, con=conn).to_json(orient="records"))


def group_by(records, key_fn):
    """Group records into {key_fn(record): [records...]}, keeping record order."""
    groups = {}
    for record in records:
        groups.setdefault(key_fn(record), []).append(record)
    return groups


def fetch_matchups(conn):
    """Current matchups, each with `games`: every past meeting of the pair."""
    df = pd.read_sql(MATCHUP_SQL, con=conn)
    df = df.drop_duplicates(subset=["projectedwinningmanager", "projectedlosingmanager"])
    matchups = json.loads(df.to_json(orient="records"))

    # A pair's games are the same whichever manager won, so key on the unordered pair.
    # Rows are also de-duplicated by (season, week, pair).
    seen = set()
    unique_games = []
    for game in run_query(conn, HISTORY_SQL):
        pair = frozenset((game["winningmanager"], game["losingmanager"]))
        key = (game["season"], game["week"], pair)
        if key not in seen:
            seen.add(key)
            unique_games.append(game)
    games_by_pair = group_by(
        unique_games, lambda g: frozenset((g["winningmanager"], g["losingmanager"]))
    )

    for matchup in matchups:
        pair = frozenset((matchup["projectedwinningmanager"], matchup["projectedlosingmanager"]))
        matchup["games"] = games_by_pair.get(pair, [])
    return matchups


def fetch_parlays(conn):
    """Per-manager parlay totals, each with `bets`: that manager's individual bets."""
    parlays = run_query(conn, PARLAY_SQL)
    bets_by_manager = group_by(run_query(conn, PARLAY_BETS_SQL), lambda b: b["manager"])
    for parlay in parlays:
        parlay["bets"] = bets_by_manager.get(parlay["manager"], [])
    return parlays


def fetch_weekly_scores(conn):
    return run_query(conn, WEEKLY_SCORES_SQL)


# League Lore data, keyed by the name the page script reads from `D`.
HALL_OF_FAME_QUERIES = {
    "champions": CHAMPIONS_SQL,
    "championshipGames": CHAMPIONSHIP_GAMES_SQL,
    "firstRoundByes": FIRST_ROUND_BYES_SQL,
    "playoffParticipants": PLAYOFF_PARTICIPANTS_SQL,
    "allTimeRecords": ALL_TIME_RECORDS_SQL,
    "playoffRecords": PLAYOFF_RECORDS_SQL,
    "biggestPlayerGames": BIGGEST_PLAYER_GAME_SQL,
    "bestPlayerSeasons": BEST_PLAYER_SEASON_SQL,
    "topTeamGames": TOP_TEAM_GAMES_SQL,
    "bottomTeamGames": BOTTOM_TEAM_GAMES_SQL,
    "ironMan": IRON_MAN_SQL,
    "playerLoyalty": PLAYER_LOYALTY_SQL,
    "weeklyExtremes": WEEKLY_EXTREMES_SQL,
    "allTimeExtremes": ALL_TIME_EXTREMES_SQL,
    "rivalryTrophies": RIVALRY_TROPHIES_SQL,
    "seasonStandings": SEASON_STANDINGS_SQL,
}


def fetch_hall_of_fame(conn):
    return {key: run_query(conn, sql) for key, sql in HALL_OF_FAME_QUERIES.items()}


# ---------------------------------------------------------------- page rendering

@dataclass
class Page:
    filename: str
    nav_label: str
    title: str
    description: str
    subtitle: str
    script: str  # key into PAGE_SCRIPTS
    data: dict


def nav_html(pages, active_filename):
    """Navigation links for every page, marking the active one."""
    links = []
    for page in pages:
        current = ' aria-current="page"' if page.filename == active_filename else ""
        links.append(f'<a href="{page.filename}"{current}>{page.nav_label}</a>')
    return "".join(links)


def fill_placeholders(template, values):
    """Replace each __NAME__ in `template` with values["NAME"], in a single pass."""
    pattern = re.compile("__(" + "|".join(values) + ")__")
    return pattern.sub(lambda match: values[match.group(1)], template)


def render_page(page, pages, updated):
    # "</" would end the inline <script> early if it appeared inside the JSON.
    payload = json.dumps(page.data).replace("</", "<\\/")
    return fill_placeholders(
        PAGE_TEMPLATE,
        {
            "TITLE": page.title,
            "DESC": page.description,
            "H1": page.title,
            "SUB": page.subtitle,
            "NAV": nav_html(pages, page.filename),
            "UPDATED": updated,
            "STYLE": STYLE_CSS,
            "THEME_JS": THEME_JS,
            "COMMON_JS": COMMON_JS,
            "PAGE_JS": PAGE_SCRIPTS[page.script],
            "DATA": payload,
        },
    )


# ---------------------------------------------------------------- page definitions

def to_int(value):
    return int(value) if value is not None else None


def build_pages(matchups, parlays, weekly_scores, hall_of_fame):
    season = to_int(matchups[0]["season"]) if matchups else None
    week = to_int(matchups[0]["week"]) if matchups else None
    score_week = to_int(weekly_scores[0]["week"]) if weekly_scores else None
    score_season = to_int(weekly_scores[0]["season"]) if weekly_scores else season
    season_label = f"{season} season" if season else "This season"

    return [
        Page(
            filename="index.html",
            nav_label="Matchups",
            title=f"{LEAGUE} - Week {week}" if week else f"{LEAGUE} - Matchups",
            description="Fantasy football matchups with head-to-head history: all-time series, closest finish, and biggest blowout.",
            subtitle=f"{season_label}: head-to-head history for every matchup",
            script="matchups",
            data={"matchups": matchups},
        ),
        Page(
            filename="scores.html",
            nav_label="Weekly Scores",
            title=f"{LEAGUE} - Week {score_week} Scores" if score_week else f"{LEAGUE} - Weekly Scores",
            description="Every manager's score from the latest completed fantasy football week, with last place responsible for next week's parlay.",
            subtitle=(
                f"{score_season} season: Week {score_week} scores"
                if score_week
                else "Scores from the latest completed week"
            ),
            script="scores",
            data={"scores": weekly_scores},
        ),
        Page(
            filename="parlays.html",
            nav_label="Parlays",
            title=f"{LEAGUE} - Parlays",
            description="Parlay hits and misses for each manager this fantasy football season.",
            subtitle=f"{season_label}: hits and misses by manager",
            script="parlays",
            data={"parlays": parlays},
        ),
        Page(
            filename="halloffame.html",
            nav_label="League Lore",
            title=f"{LEAGUE} - League Lore",
            description="League champions, playoff history, MVP awards, player loyalty, rivalry trophies, and all-time records.",
            subtitle="Champions, MVPs, Iron Men, Rivalries & All-Time Records",
            script="hall_of_fame",
            data=hall_of_fame,
        ),
    ]


# ---------------------------------------------------------------- main

def database_url_from_env():
    """DATABASE_URL, rewritten so SQLAlchemy uses the psycopg2 driver."""
    url = os.environ["DATABASE_URL"]
    for scheme in ("postgres://", "postgresql://"):
        if url.startswith(scheme):
            return "postgresql+psycopg2://" + url[len(scheme):]
    return url


def main():
    engine = create_engine(database_url_from_env())
    with engine.connect() as conn:
        matchups = fetch_matchups(conn)
        parlays = fetch_parlays(conn)
        weekly_scores = fetch_weekly_scores(conn)
        hall_of_fame = fetch_hall_of_fame(conn)

    pages = build_pages(matchups, parlays, weekly_scores, hall_of_fame)
    updated = datetime.now(timezone.utc).strftime("%b %d, %Y")

    OUTPUT_DIR.mkdir(exist_ok=True)
    for page in pages:
        (OUTPUT_DIR / page.filename).write_text(render_page(page, pages, updated), encoding="utf-8")

    print(
        f"Wrote site/index.html ({len(matchups)} matchups), "
        f"site/scores.html ({len(weekly_scores)} scores), "
        f"site/parlays.html ({len(parlays)} managers), "
        f"and site/halloffame.html (League Lore)"
    )


# ======================================================================
# Front-end assets (embedded so the whole build is one file)
#
# __NAME__ markers in PAGE_TEMPLATE are filled in by render_page().
# These are raw strings, so backslashes in the CSS/JS stay as written.
# ======================================================================

PAGE_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<meta name="description" content="__DESC__">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@600;700&family=Barlow:wght@400;500&display=swap" rel="stylesheet">
<style>
__STYLE__
</style>
</head>
<body>
<main>
  <header>
    <h1>__H1__</h1>
    <p>__SUB__</p>
    <div class="header-row">
      <nav aria-label="Pages">__NAV__</nav>
      <button class="theme-toggle" aria-label="Toggle dark mode" title="Toggle dark mode">
        <span class="sun" aria-hidden="true">☀️</span>
        <span class="moon" aria-hidden="true">🌙</span>
      </button>
    </div>
  </header>
  <div id="app"></div>
  <footer>Updated __UPDATED__</footer>
</main>
<script>
__THEME_JS__

const D = __DATA__;

__COMMON_JS__

__PAGE_JS__
</script>
</body>
</html>
"""

STYLE_CSS = r"""
/* ===== DESIGN TOKENS (light default, dark via OS preference or data-theme) ===== */
:root {
  --paper: #eef1f4; --ink: #14213d; --muted: #5b6679; --rule: #cfd6df;
  --turf: #2e6b4f; --gold: #d9a21b;
  --display: "Barlow Condensed", "Arial Narrow", sans-serif;
  --body: "Barlow", system-ui, sans-serif;
}
@media (prefers-color-scheme: dark) {
  :root { --paper: #0f1726; --ink: #e8edf4; --muted: #94a1b6; --rule: #26324a; --turf: #4c9b76; --gold: #e8b73a; }
}

/* Forced theme overrides (set via JS + localStorage) */
html[data-theme="light"] {
  --paper: #eef1f4; --ink: #14213d; --muted: #5b6679; --rule: #cfd6df;
  --turf: #2e6b4f; --gold: #d9a21b;
}
html[data-theme="dark"] {
  --paper: #0f1726; --ink: #e8edf4; --muted: #94a1b6; --rule: #26324a; --turf: #4c9b76; --gold: #e8b73a;
}

/* ===== BASE LAYOUT ===== */
* { box-sizing: border-box; }
body { margin: 0; background: var(--paper); color: var(--ink); font: 17px/1.5 var(--body); }
main { max-width: 880px; margin: 0 auto; padding: 48px 20px 72px; }
header { border-bottom: 4px solid var(--gold); padding-bottom: 16px; margin-bottom: 8px; }
h1 { margin: 0; font: 700 clamp(44px, 11vw, 84px)/0.95 var(--display); letter-spacing: -0.01em; }
header p { margin: 8px 0 0; color: var(--muted); }
.header-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 16px; margin-top: 16px; }
nav { display: flex; gap: 20px; margin-top: 16px; font-weight: 500; flex-wrap: wrap; }
nav a { color: var(--muted); text-decoration: none; padding-bottom: 2px; border-bottom: 2px solid transparent; }
nav a:hover { color: var(--ink); }
nav a[aria-current] { color: var(--ink); border-bottom-color: var(--turf); }

/* ===== THEME TOGGLE ===== */
.theme-toggle {
  background: none;
  border: 1px solid var(--rule);
  border-radius: 50%;
  width: 40px;
  height: 40px;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  color: var(--ink);
  font-size: 18px;
  transition: background 0.2s, border-color 0.2s, transform 0.2s;
  flex-shrink: 0;
}
.theme-toggle:hover {
  background: color-mix(in srgb, var(--gold) 15%, var(--paper));
  border-color: var(--gold);
  transform: scale(1.05);
}
.theme-toggle:focus-visible {
  outline: 2px solid var(--gold);
  outline-offset: 2px;
}
.theme-toggle .sun { display: none; }
.theme-toggle .moon { display: inline; }
html[data-theme="light"] .theme-toggle .sun { display: inline; }
html[data-theme="light"] .theme-toggle .moon { display: none; }
html[data-theme="dark"] .theme-toggle .sun { display: none; }
html[data-theme="dark"] .theme-toggle .moon { display: inline; }

/* ===== MATCHUPS PAGE ===== */
.matchup { padding: 32px 0; border-bottom: 1px solid var(--rule); }
.teams { display: grid; grid-template-columns: 1fr auto 1fr; gap: 16px; align-items: baseline; }
.name { font: 700 clamp(28px, 6vw, 40px)/1.05 var(--display); overflow-wrap: anywhere; }
.teams .b { text-align: right; }
.vs { color: var(--muted); font-size: 15px; }
.tag { display: block; font: 400 14px/1.4 var(--body); color: var(--turf); margin-top: 2px; }
.series { margin: 20px 0 4px; }
.bar { display: flex; height: 10px; gap: 2px; }
.bar span { display: block; min-width: 3px; }
.bar .a { background: var(--turf); }
.bar .b { background: var(--ink); opacity: 0.8; }
.bar .none { background: var(--rule); flex: 1; }
.series p { margin: 8px 0 0; font-weight: 500; }
.ledger { display: grid; grid-template-columns: 1fr 1fr; gap: 24px; margin-top: 20px; }
.game h4 { margin: 0; font: 500 15px/1.3 var(--body); color: var(--muted); }
.margin { font: 700 56px/1 var(--display); color: var(--gold); margin: 2px 0 4px; }
.game p { margin: 0; font-size: 15px; }
.game .when { color: var(--muted); }
.first, .empty { margin: 16px 0 0; color: var(--muted); }

/* ===== PARLAYS PAGE ===== */
.prow { display: grid; grid-template-columns: 56px 1fr; gap: 12px; padding: 22px 0; border-bottom: 1px solid var(--rule); }
.rank { font: 700 44px/1 var(--display); color: var(--gold); }
.prow .name { font-size: clamp(26px, 5vw, 34px); }
.track { margin: 8px 0 6px; }
.prow p { margin: 0; font-size: 15px; color: var(--muted); }
.bets { margin-top: 12px; }
.bets summary { cursor: pointer; font-weight: 500; font-size: 15px; color: var(--turf); }
.bets summary:hover { color: var(--ink); }
.betlist { list-style: none; margin: 10px 0 0; padding: 0; border-top: 1px solid var(--rule); }
.betlist li { display: grid; grid-template-columns: 52px 1fr auto; gap: 12px; align-items: baseline; padding: 8px 0; border-bottom: 1px solid var(--rule); font-size: 15px; }
.betlist .wk { color: var(--muted); }
.betlist .bet { overflow-wrap: anywhere; }
.betlist.games li { grid-template-columns: 110px 1fr auto; }
.res { font-weight: 500; }
.res.hit { color: var(--turf); }
.res.miss, .res.pending { color: var(--muted); }

/* ===== SCORES PAGE ===== */
.score-callout { margin: 24px 0; padding: 18px 20px; border-left: 5px solid var(--gold); background: color-mix(in srgb, var(--gold) 12%, var(--paper)); }
.score-callout h2 { margin: 0 0 4px; font: 700 28px/1.1 var(--display); }
.score-callout p { margin: 4px 0; }
.score-table { width: 100%; border-collapse: collapse; margin-top: 16px; }
.score-table th, .score-table td { padding: 12px 10px; text-align: left; border-bottom: 1px solid var(--rule); }
.score-table th { color: var(--muted); font-size: 14px; font-weight: 500; }
.score-table .points { text-align: right; font-variant-numeric: tabular-nums; }
.score-table .lowest { background: color-mix(in srgb, var(--gold) 12%, var(--paper)); font-weight: 500; }
.score-table .lowest .points { color: var(--turf); }
.score-badge { display: inline-block; margin-left: 8px; color: var(--turf); font-size: 13px; font-weight: 500; }

/* ===== LEAGUE LORE / HALL OF FAME STYLES ===== */
.section { margin-top: 56px; }
.section h2 { margin: 0 0 20px; font: 700 clamp(30px, 6vw, 44px)/1.05 var(--display); color: var(--ink); display: flex; align-items: center; gap: 12px; }
.section h2::before { content: ""; width: 6px; height: 100%; background: var(--gold); border-radius: 3px; }
.section h3 { margin: 28px 0 14px; font: 600 22px/1.2 var(--display); color: var(--turf); }

.champion { display: grid; grid-template-columns: 90px 1fr; gap: 24px; align-items: center; padding: 28px; background: linear-gradient(90deg, color-mix(in srgb, var(--gold) 12%, var(--paper)), var(--paper)); border-left: 6px solid var(--gold); margin-bottom: 20px; border-radius: 0 12px 12px 0; transition: transform 0.2s, box-shadow 0.2s; }
.champion:hover { transform: translateX(4px); box-shadow: 0 8px 24px color-mix(in srgb, var(--gold) 25%, transparent); }
.champion .season { font: 700 56px/1 var(--display); color: var(--gold); text-align: center; text-shadow: 0 2px 8px color-mix(in srgb, var(--gold) 30%, transparent); }
.champion .info { display: flex; flex-direction: column; gap: 6px; }
.champion .name { font: 700 clamp(30px, 6vw, 40px)/1.1 var(--display); }
.champion .name .trophy { font-size: 1.1em; margin-left: 8px; vertical-align: -2px; }
.champion .team { color: var(--muted); font-size: 16px; font-weight: 500; }

.championship-game { display: grid; grid-template-columns: 1fr auto 1fr; gap: 20px; align-items: center; padding: 22px 0; border-bottom: 1px solid var(--rule); }
.championship-game:last-child { border-bottom: none; }
.championship-game .team { display: flex; flex-direction: column; gap: 4px; }
.championship-game .team.winner { }
.championship-game .team.winner .name { color: var(--turf); }
.championship-game .team .name { font: 700 24px/1.2 var(--display); display: flex; align-items: center; gap: 8px; }
.championship-game .team .score { font-variant-numeric: tabular-nums; font-weight: 600; font-size: 18px; color: var(--ink); }
.championship-game .team .record { font-size: 14px; color: var(--muted); }
.championship-game .vs { color: var(--muted); font-size: 16px; text-align: center; font-weight: 500; letter-spacing: 0.1em; }

.award-table { width: 100%; border-collapse: collapse; font-size: 14px; }
.award-table th, .award-table td { padding: 12px 10px; text-align: left; border-bottom: 1px solid var(--rule); }
.award-table th { color: var(--muted); font-weight: 500; font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; background: color-mix(in srgb, var(--gold) 5%, var(--paper)); }
.award-table tr:hover { background: color-mix(in srgb, var(--gold) 6%, var(--paper)); }
.award-table .rank { font: 700 22px/1 var(--display); color: var(--gold); width: 48px; }
.award-table .name { font: 600 16px/1.3 var(--body); }
.award-table .player { font-weight: 500; }
.award-table .pos { color: var(--muted); font-size: 12px; text-transform: uppercase; }
.award-table .points { text-align: right; font-variant-numeric: tabular-nums; font-weight: 600; color: var(--turf); }
.award-table .season { color: var(--muted); font-size: 13px; }

.record-row { display: grid; grid-template-columns: 52px 1fr auto auto; gap: 16px; align-items: center; padding: 18px 0; border-bottom: 1px solid var(--rule); transition: background 0.2s; }
.record-row:hover { background: color-mix(in srgb, var(--gold) 5%, var(--paper)); }
.record-row .rank { font: 700 40px/1 var(--display); color: var(--gold); text-align: right; }
.record-row .name { font: 700 24px/1.2 var(--display); }
.record-row .stats { display: flex; gap: 20px; align-items: baseline; font-size: 15px; }
.record-row .stat { display: flex; flex-direction: column; gap: 3px; }
.record-row .stat-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.08em; }
.record-row .stat-value { font-variant-numeric: tabular-nums; font-weight: 600; }
.record-row .pct { color: var(--turf); font-weight: 700; }

.accordion { border-top: 1px solid var(--rule); }
.accordion summary { cursor: pointer; padding: 18px 0; font-weight: 600; color: var(--turf); list-style: none; font-size: 16px; display: flex; align-items: center; gap: 10px; transition: color 0.2s; }
.accordion summary::-webkit-details-marker { display: none; }
.accordion summary::before { content: "▸"; display: inline-block; width: 20px; transition: transform 0.2s; font-size: 14px; }
.accordion[open] summary::before { transform: rotate(90deg); }
.accordion summary:hover { color: var(--ink); }
.accordion-list { list-style: none; margin: 0; padding: 8px 0 0; }
.accordion-list li { display: grid; grid-template-columns: 90px 1fr; gap: 16px; padding: 10px 0; border-bottom: 1px solid var(--rule); font-size: 14px; }
.accordion-list .seed { color: var(--muted); font-weight: 600; }
.accordion-list .participants { display: flex; flex-wrap: wrap; gap: 8px; }
.accordion-list .participant { padding: 4px 12px; background: color-mix(in srgb, var(--gold) 15%, var(--paper)); border-radius: 20px; font-size: 13px; font-weight: 500; }
.accordion-list .participant.bye { background: color-mix(in srgb, var(--turf) 20%, var(--paper)); color: var(--turf); font-weight: 600; }
.accordion-list .participant.champ { background: var(--gold); color: var(--ink); }

.season-block { margin-bottom: 32px; }
.season-block h3 { margin-bottom: 12px; }
.season-table { width: 100%; border-collapse: collapse; font-size: 14px; }
.season-table th, .season-table td { padding: 10px 12px; text-align: left; border-bottom: 1px solid var(--rule); }
.season-table th { color: var(--muted); font-weight: 500; font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; }
.season-table .rank { font: 700 24px/1 var(--display); color: var(--gold); width: 48px; }
.season-table .rank.champ { color: var(--turf); }
.season-table .name { font-weight: 600; }
.season-table .record { font-variant-numeric: tabular-nums; color: var(--muted); }
.season-table .points { text-align: right; font-variant-numeric: tabular-nums; font-weight: 500; }

.rivalry-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 16px; }
.rivalry-card { padding: 20px; background: var(--paper); border: 1px solid var(--rule); border-radius: 10px; border-top: 4px solid var(--gold); transition: transform 0.2s, box-shadow 0.2s; }
.rivalry-card:hover { transform: translateY(-2px); box-shadow: 0 8px 20px color-mix(in srgb, var(--gold) 15%, transparent); }
.rivalry-card .matchup { font: 700 20px/1.2 var(--display); margin-bottom: 12px; }
.rivalry-card .matchup .winner { color: var(--turf); }
.rivalry-card .matchup .loser { color: var(--muted); }
.rivalry-card .stats { display: flex; justify-content: space-between; font-size: 14px; }
.rivalry-card .stat { text-align: center; }
.rivalry-card .stat-value { font: 700 28px/1 var(--display); color: var(--ink); }
.rivalry-card .stat-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; margin-top: 4px; }
.rivalry-card .pct .stat-value { color: var(--turf); }

.week-extremes { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
.extreme-card { padding: 20px; background: var(--paper); border: 1px solid var(--rule); border-radius: 10px; }
.extreme-card.blowout { border-top: 4px solid #e04040; }
.extreme-card.nailbiter { border-top: 4px solid var(--turf); }
.extreme-card .label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.1em; color: var(--muted); margin-bottom: 8px; font-weight: 600; }
.extreme-card .matchup { font: 600 18px/1.3 var(--display); margin-bottom: 6px; }
.extreme-card .score { font-variant-numeric: tabular-nums; color: var(--muted); font-size: 14px; }
.extreme-card .diff { font: 700 24px/1 var(--display); color: var(--gold); margin-top: 8px; }
.extreme-card.blowout .diff { color: #e04040; }
.extreme-card.nailbiter .diff { color: var(--turf); }

.alltime-extreme { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-top: 20px; }
.alltime-card { padding: 28px; background: linear-gradient(135deg, color-mix(in srgb, var(--gold) 10%, var(--paper)), var(--paper)); border-radius: 14px; border: 1px solid color-mix(in srgb, var(--gold) 30%, var(--rule)); text-align: center; }
.alltime-card.closest { background: linear-gradient(135deg, color-mix(in srgb, var(--turf) 10%, var(--paper)), var(--paper)); border-color: color-mix(in srgb, var(--turf) 30%, var(--rule)); }
.alltime-card .icon { font-size: 48px; margin-bottom: 12px; }
.alltime-card .title { font: 600 14px/1 var(--body); text-transform: uppercase; letter-spacing: 0.1em; color: var(--muted); margin-bottom: 8px; }
.alltime-card .matchup { font: 700 28px/1.2 var(--display); margin-bottom: 6px; }
.alltime-card .score { font-variant-numeric: tabular-nums; color: var(--muted); margin-bottom: 12px; }
.alltime-card .diff { font: 700 40px/1 var(--display); }
.alltime-card.blowout .diff { color: #e04040; }
.alltime-card.closest .diff { color: var(--turf); }

.loyalty-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 14px; }
.loyalty-card { padding: 18px; background: var(--paper); border: 1px solid var(--rule); border-radius: 10px; border-left: 4px solid var(--turf); }
.loyalty-card .player-name { font: 700 17px/1.3 var(--display); margin-bottom: 4px; }
.loyalty-card .player-meta { display: flex; gap: 12px; font-size: 13px; color: var(--muted); margin-bottom: 8px; }
.loyalty-card .stat-row { display: flex; justify-content: space-between; font-size: 14px; }
.loyalty-card .stat-label { color: var(--muted); }
.loyalty-card .stat-value { font-weight: 600; font-variant-numeric: tabular-nums; }

.ironman-list { display: grid; gap: 12px; }
.ironman-item { display: grid; grid-template-columns: 48px 1fr auto; gap: 16px; align-items: center; padding: 14px 16px; background: var(--paper); border: 1px solid var(--rule); border-radius: 10px; border-left: 4px solid var(--gold); }
.ironman-item .rank { font: 700 28px/1 var(--display); color: var(--gold); text-align: right; }
.ironman-item .info { display: flex; flex-direction: column; gap: 3px; }
.ironman-item .player { font: 600 16px/1.3 var(--body); }
.ironman-item .meta { font-size: 13px; color: var(--muted); }
.ironman-item .games { font: 700 22px/1 var(--display); color: var(--turf); text-align: right; }

.badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; }
.badge.gold { background: var(--gold); color: var(--ink); }
.badge.turf { background: var(--turf); color: var(--paper); }
.badge.muted { background: var(--rule); color: var(--muted); }

@media (max-width: 720px) {
  .championship-game { grid-template-columns: 1fr; gap: 10px; text-align: center; }
  .championship-game .vs { text-align: center; }
  .record-row { grid-template-columns: 44px 1fr; gap: 10px; }
  .record-row .stats { grid-column: span 2; justify-content: space-between; }
  .accordion-list li { grid-template-columns: 80px 1fr; }
  .week-extremes { grid-template-columns: 1fr; }
  .alltime-extreme { grid-template-columns: 1fr; }
  .rivalry-grid { grid-template-columns: 1fr; }
  .loyalty-grid { grid-template-columns: 1fr; }
  .ironman-item { grid-template-columns: 40px 1fr auto; gap: 12px; }
  .champion { grid-template-columns: 70px 1fr; gap: 16px; padding: 20px; }
  .champion .season { font-size: 42px; }
}
@media (max-width: 560px) {
  nav { gap: 12px; }
  .teams { grid-template-columns: 1fr; gap: 4px; }
  .teams .b { text-align: left; }
  .ledger { grid-template-columns: 1fr; gap: 20px; }
}
"""

THEME_JS = r"""
/* Attach the theme control before page rendering code runs, and tolerate
   browsers that block localStorage (such as some file:// contexts). */
(function() {
  const root = document.documentElement;
  const toggle = document.querySelector('.theme-toggle');
  const readSaved = () => { try { return localStorage.getItem('theme'); } catch (_) { return null; } };
  const save = value => { try { localStorage.setItem('theme', value); } catch (_) {} };
  const media = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  const saved = readSaved();
  root.setAttribute('data-theme', saved || (media && media.matches ? 'dark' : 'light'));

  if (toggle) toggle.addEventListener('click', () => {
    const next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    root.setAttribute('data-theme', next);
    save(next);
  });

  if (media) media.addEventListener('change', event => {
    if (!readSaved()) root.setAttribute('data-theme', event.matches ? 'dark' : 'light');
  });
})();
"""

COMMON_JS = r"""
// Helpers shared by every page. Each page script is appended after this file
// and renders into #app using the data object `D` declared just before it.

const app = document.getElementById("app");

/** Create an element: $(tag, className?, textContent?). */
const $ = (tag, cls, txt) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (txt != null) e.textContent = txt;
  return e;
};

/** Format a point total, dropping trailing zeros (12.50 -> "12.5"). */
const pts = n => String(Number(Number(n).toFixed(2)));

/** "1 hit" / "2 hits". */
const plural = (n, one, many) => n + " " + (n === 1 ? one : many);

/** True when `rows` is a non-empty array. */
const hasRows = rows => Boolean(rows && rows.length);

/** Group rows into { [row[key]]: [rows...] }, preserving row order. */
function groupBy(rows, key) {
  const groups = {};
  rows.forEach(row => {
    if (!groups[row[key]]) groups[row[key]] = [];
    groups[row[key]].push(row);
  });
  return groups;
}

/** The keys of a groupBy() result, newest season first. */
const newestFirst = groups => Object.keys(groups).sort((a, b) => b - a);

/**
 * Two-segment proportional bar (e.g. wins vs losses). Segments are sized with
 * flex; an empty bar renders a neutral placeholder. With skipZero, a segment
 * whose count is 0 is omitted instead of rendered with zero width.
 */
function resultBar(aCount, bCount, { skipZero = false } = {}) {
  const bar = $("div", "bar");
  if (aCount + bCount === 0) {
    bar.append($("span", "none"));
    return bar;
  }
  [["a", aCount], ["b", bCount]].forEach(([cls, count]) => {
    if (skipZero && count <= 0) return;
    const segment = $("span", cls);
    segment.style.flex = count;
    bar.append(segment);
  });
  return bar;
}

/**
 * Collapsible list: a <details> with a summary line and one <li> per row.
 * `cellsFor(row)` returns the elements that go inside each <li>.
 */
function collapsibleList(summaryText, listClass, rows, cellsFor) {
  const details = $("details", "bets");
  details.append($("summary", null, summaryText));
  const list = $("ul", listClass);
  rows.forEach(row => {
    const li = $("li");
    li.append(...cellsFor(row));
    list.append(li);
  });
  details.append(list);
  return details;
}
"""

PAGE_SCRIPTS = {
    "matchups": r"""
// Matchups page: head-to-head history for each of the current week's matchups.

/** One "closest finish" / "biggest blowout" card. */
function gameCard(label, diff, winner, loser, winnerPoints, loserPoints, week, season) {
  const card = $("div", "game");
  card.append(
    $("h4", null, label),
    $("div", "margin", pts(diff)),
    $("p", null, winner + " beat " + loser + " " + pts(winnerPoints) + " to " + pts(loserPoints)),
    $("p", "when", "Week " + week + ", " + season + " season")
  );
  return card;
}

function teamsHeader(projectedWinner, projectedLoser) {
  const teams = $("div", "teams");
  const winner = $("div", "name", projectedWinner);
  winner.append($("span", "tag", "Projected winner"));
  teams.append(winner, $("div", "vs", "vs"), $("div", "name b", projectedLoser));
  return teams;
}

/** Lifetime series bar plus a one-line summary of who leads. */
function seriesBlock(winnerName, loserName, wins, losses) {
  const summary = wins > losses ? winnerName + " leads the series " + wins + "–" + losses
                : losses > wins ? loserName + " leads the series " + losses + "–" + wins
                : "Series tied " + wins + "–" + losses;
  const series = $("div", "series");
  series.append(resultBar(wins, losses), $("p", null, summary));
  return series;
}

function ledgerBlock(m) {
  const block = $("div", "ledger");
  block.append(
    gameCard("Closest finish", m.smallestpointdifferential, m.winningmanager_s, m.losingmanager_s,
             m.winningpoints_s, m.losingpoints_s, m.week_s, m.season_s),
    gameCard("Biggest blowout", m.largestpointdifferential, m.winningmanager_l, m.losingmanager_l,
             m.winningpoints_l, m.losingpoints_l, m.week_l, m.season_l)
  );
  return block;
}

function meetingCells(game) {
  return [
    $("span", "wk", game.season + " Wk " + game.week),
    $("span", "bet", game.winningmanager + " beat " + game.losingmanager + " " +
                     pts(game.winningpoints) + " to " + pts(game.losingpoints)),
    $("span", "res", pts(game.pointdiff))
  ];
}

function matchupCard(m) {
  const card = $("article", "matchup");
  card.append(teamsHeader(m.projectedwinningmanager, m.projectedlosingmanager));

  // season_s is null when the two managers have never met.
  if (m.season_s == null) {
    card.append($("p", "first", "First meeting. These two have not played each other before."));
    return card;
  }

  card.append(
    seriesBlock(m.projectedwinningmanager, m.projectedlosingmanager, m.lifetimewins, m.lifetimelosses),
    ledgerBlock(m)
  );

  const games = m.games || [];
  if (games.length > 0) {
    card.append(collapsibleList("All meetings (" + games.length + ")", "betlist games", games, meetingCells));
  }
  return card;
}

if (D.matchups.length === 0) {
  app.append($("p", "empty", "No matchups yet. This page fills in once the current week's matchups are in the database."));
} else {
  D.matchups.forEach(m => app.append(matchupCard(m)));
}
""",
    "parlays": r"""
// Parlays page: this season's parlay hits and misses for each manager.

const HIT_LABELS = { hit: "Hit", miss: "Miss", pending: "Pending" };

/** Bet outcome from the `hit` column: "Y" = hit, "N" = miss, anything else pending. */
const betOutcome = hit => hit === "Y" ? "hit" : hit === "N" ? "miss" : "pending";

function hitRateSummary(hits, misses) {
  const total = hits + misses;
  if (total === 0) return "No settled parlays";
  return plural(hits, "hit", "hits") + ", " + plural(misses, "miss", "misses") +
         " (" + Math.round(100 * hits / total) + "% hit rate)";
}

function betCells(bet) {
  const outcome = betOutcome(bet.hit);
  return [
    $("span", "wk", bet.week == null ? "" : "Wk " + bet.week),
    $("span", "bet", bet.bet),
    $("span", "res " + outcome, HIT_LABELS[outcome])
  ];
}

/** Bar scaled so the manager with the most parlays fills the row (minimum 8% wide). */
function parlayTrack(hits, misses, mostParlays) {
  const track = $("div", "track");
  track.style.width = Math.max(8, 100 * (hits + misses) / mostParlays) + "%";
  track.append(resultBar(hits, misses, { skipZero: true }));
  return track;
}

function parlayRow(r, rank, mostParlays) {
  const who = $("div", "who");
  who.append(
    $("div", "name", r.manager),
    parlayTrack(r.parlay_hits, r.parlay_misses, mostParlays),
    $("p", null, hitRateSummary(r.parlay_hits, r.parlay_misses))
  );

  const bets = r.bets || [];
  if (bets.length > 0) {
    who.append(collapsibleList("This season's parlays (" + bets.length + ")", "betlist", bets, betCells));
  }

  const row = $("article", "prow");
  row.append($("div", "rank", rank), who);
  return row;
}

const rows = D.parlays;
if (rows.length === 0) {
  app.append($("p", "empty", "No parlays recorded this season yet."));
} else {
  const mostParlays = Math.max(1, ...rows.map(r => r.parlay_hits + r.parlay_misses));

  // Rows arrive sorted by hits; managers with equal hits share a rank.
  let rank = 0, previousHits = null;
  rows.forEach((r, i) => {
    if (r.parlay_hits !== previousHits) {
      rank = i + 1;
      previousHits = r.parlay_hits;
    }
    app.append(parlayRow(r, rank, mostParlays));
  });
}
""",
    "scores": r"""
// Scores page: every manager's score from the latest completed week.

/** Banner naming whoever scored lowest (ties included) and owes next week's parlay. */
function lastPlaceCallout(week, season, lastPlace) {
  const callout = $("section", "score-callout");
  callout.append($("h2", null, "Last place — Week " + week + " (" + season + ")"));
  callout.append($("p", null, "Responsible for next week's parlay"));
  lastPlace.forEach(r => callout.append($("p", null,
    r.manager_nickname + " — " + pts(r.points) + " points")));
  return callout;
}

function scoreTableHeader() {
  const header = $("tr");
  ["Manager", "Team", "Points"].forEach((label, index) => {
    const th = $("th", index === 2 ? "points" : null, label);
    th.scope = "col";
    header.append(th);
  });
  const head = $("thead");
  head.append(header);
  return head;
}

function scoreTableRow(r, isLastPlace) {
  const row = $("tr", isLastPlace ? "lowest" : null);
  const score = $("td", "points", pts(r.points));
  if (isLastPlace) score.append($("span", "score-badge", "Responsible for next week's parlay"));
  row.append(
    $("td", null, r.manager_nickname || "Unknown manager"),
    $("td", null, r.team_name || ""),
    score
  );
  return row;
}

const rows = D.scores;
if (rows.length === 0) {
  app.append($("p", "empty", "No completed weekly scores are available yet."));
} else {
  const { week, season } = rows[0];
  const lowest = Math.min(...rows.map(r => Number(r.points)));
  const isLastPlace = r => Number(r.points) === lowest;

  app.append(lastPlaceCallout(week, season, rows.filter(isLastPlace)));

  const body = $("tbody");
  rows.forEach(r => body.append(scoreTableRow(r, isLastPlace(r))));
  const table = $("table", "score-table");
  table.append(scoreTableHeader(), body);
  app.append(table);
}
""",
    "hall_of_fame": r"""
// League Lore (Hall of Fame) page: champions, playoff history, awards and records.
//
// Each section is its own render function that reads one key of `D` and does
// nothing when that data is empty. The calls at the bottom set the page order.

// ---------------------------------------------------------------- helpers

/** Append a titled <section> to the page; skipped when `rows` is empty. */
function addSection(title, rows, fill) {
  if (!hasRows(rows)) return;
  const section = $("section", "section");
  section.append($("h2", null, title));
  fill(section, rows);
  app.append(section);
}

/** A <td> with an optional class. */
const cell = (cls, value) => `<td${cls ? ` class="${cls}"` : ""}>${value}</td>`;

/**
 * A table with a header row and one body row per entry.
 * `cellsFor(row, index)` returns the row's <td> markup; `rowClass(row)` is optional.
 */
function dataTable(className, headers, rows, cellsFor, rowClass = () => null) {
  const table = $("table", className);
  table.innerHTML = `<thead><tr>${headers.map(h => `<th>${h}</th>`).join("")}</tr></thead>`;
  const body = $("tbody");
  rows.forEach((row, index) => {
    const tr = $("tr", rowClass(row));
    tr.innerHTML = cellsFor(row, index);
    body.append(tr);
  });
  table.append(body);
  return table;
}

/** A collapsed <details> whose summary is the given HTML. */
function accordion(summaryHtml) {
  const details = $("details", "accordion");
  details.innerHTML = `<summary>${summaryHtml}</summary>`;
  return details;
}

/** One "W 12" style stat inside a leaderboard row. */
function leaderboardStat(label, value, valueClass) {
  const cls = valueClass ? "stat-value " + valueClass : "stat-value";
  return `<div class="stat"><span class="stat-label">${label}</span><span class="${cls}">${value}</span></div>`;
}

/** A ranked leaderboard row: rank, manager name and a strip of stats. */
function leaderboardRow(rank, name, stats) {
  const row = $("div", "record-row");
  row.innerHTML = `
    <div class="rank">${rank}</div>
    <div class="name">${name}</div>
    <div class="stats">${stats.join("")}</div>
  `;
  return row;
}

/** One label/value line on a player loyalty card. */
const loyaltyStat = (label, value) => `
      <div class="stat-row">
        <span class="stat-label">${label}</span>
        <span class="stat-value">${value}</span>
      </div>`;

/** Rank-1 detection used by several sections. */
const isChampion = row => row.rank === 1;

// ---------------------------------------------------------------- champions

function renderChampions() {
  addSection("🏆 League Champions", D.champions, (section, champions) => {
    champions.forEach(c => {
      const card = $("div", "champion");
      card.innerHTML = `
        <div class="season">${c.season}</div>
        <div class="info">
          <div class="name">${c.propername} <span class="trophy">🏆</span></div>
          <div class="team">${c.team_name}</div>
        </div>
      `;
      section.append(card);
    });
  });
}

function championshipGameRow(game) {
  const row = $("div", "championship-game");
  row.innerHTML = `
    <div class="team winner">
      <div class="name">${game.winning_manager} <span class="trophy">🏆</span></div>
      <div class="score">${pts(game.winning_points)} pts</div>
      <div class="record">${game.winning_team}</div>
    </div>
    <div class="vs">vs</div>
    <div class="team">
      <div class="name">${game.losing_manager} <span class="trophy-runner">🥈</span></div>
      <div class="score">${pts(game.losing_points)} pts</div>
      <div class="record">${game.losing_team}</div>
    </div>
  `;
  return row;
}

function renderChampionshipGames() {
  addSection("🏈 Championship Games", D.championshipGames, (section, rows) => {
    const bySeason = groupBy(rows, "season");
    newestFirst(bySeason).forEach(season => {
      const games = bySeason[season];
      section.append($("h3", null, season + " Season"));
      games.forEach(game => {
        section.append(championshipGameRow(game));
      });
    });
  });
}

// ---------------------------------------------------------------- playoffs

function renderFirstRoundByes() {
  addSection("🥇 Regular Season Champions (1st-Round Byes)", D.firstRoundByes, (section, byes) => {
    section.append(dataTable(
      "award-table",
      ["#", "Season", "Manager", "Record", "Points For", "Seed"],
      byes,
      b => [
        cell("rank", b.rank),
        cell("season", b.season),
        cell("name", b.propername),
        cell("", `${b.wins}-${b.losses}`),
        cell("points", pts(b.points_for)),
        cell("", `#${b.rank}`)
      ].join(""),
      () => "bye"
    ));
  });
}

function playoffParticipantItem(p) {
  const isBye = p.rank <= 2;
  const li = $("li");
  li.innerHTML = `
    <span class="seed">#${p.rank}${isBye ? " (bye)" : ""}</span>
    <span class="participants">
      <span class="participant${isBye ? " bye" : ""}${isChampion(p) ? " champ" : ""}">
        ${p.propername} (${p.wins}-${p.losses})
      </span>
    </span>
  `;
  return li;
}

function renderPlayoffParticipants() {
  addSection("📋 Playoff Appearances by Season", D.playoffParticipants, (section, rows) => {
    const bySeason = groupBy(rows, "season");
    newestFirst(bySeason).forEach(season => {
      const participants = bySeason[season].sort((a, b) => a.rank - b.rank);
      const details = accordion(`${season} Season (${participants.length} teams)`);
      const list = $("ul", "accordion-list");
      participants.forEach(p => list.append(playoffParticipantItem(p)));
      details.append(list);
      section.append(details);
    });
  });
}

// ---------------------------------------------------------------- all-time records

function renderAllTimeRecords() {
  addSection("📊 All-Time Records (Regular Season)", D.allTimeRecords, (section, records) => {
    records.forEach((r, i) => section.append(leaderboardRow(i + 1, r.propername, [
      leaderboardStat("W", r.wins),
      leaderboardStat("L", r.losses),
      leaderboardStat("PCT", Number(r.win_percentage).toFixed(3), "pct")
    ])));
  });
}

function renderPlayoffRecords() {
  addSection("⚔️ All-Time Playoff Records", D.playoffRecords, (section, records) => {
    records.forEach((r, i) => section.append(leaderboardRow(i + 1, r.propername, [
      leaderboardStat("W", r.wins),
      leaderboardStat("L", r.losses),
      leaderboardStat("Apps", r.appearances),
      leaderboardStat("Chips", r.championships)
    ])));
  });
}

// ---------------------------------------------------------------- MVP awards

/** Shared by the "highest" and "lowest" single-game team score tables. */
function teamScoreTable(rows) {
  return dataTable(
    "award-table",
    ["#", "Season", "Week", "Manager", "Team", "Points"],
    rows,
    (g, i) => [
      cell("rank", i + 1),
      cell("season", g.season),
      cell("season", `Wk ${g.week}`),
      cell("name", g.manager),
      cell("", g.team_name),
      cell("points", pts(g.points))
    ].join("")
  );
}

function renderMvpAwards() {
  addSection("⚡ MVP Awards", D.biggestPlayerGames, (section, biggestGames) => {
    section.append($("h3", null, "Biggest Single-Game Player Performances"));
    section.append(dataTable(
      "award-table",
      ["#", "Season", "Week", "Manager", "Team", "Player", "Pos", "Points", "Opponent", "Opp. Team", "Week Winner"],
      biggestGames,
      (g, i) => [
        cell("rank", i + 1),
        cell("season", g.season),
        cell("season", `Wk ${g.week}`),
        cell("name", g.manager),
        cell("", g.team_name),
        cell("player", g.player_name),
        cell("pos", g.played_position),
        cell("points", pts(g.points)),
        cell("name", g.opponent || "—"),
        cell("", g.opponent_name || "—"),
        cell("name", g.week_winner ? `<strong>${g.week_winner}</strong>` : "—")
      ].join("")
    ));

    if (hasRows(D.bestPlayerSeasons)) {
      section.append($("h3", null, "Best Player Seasons (Total Points)"));
      section.append(dataTable(
        "award-table",
        ["#", "Season", "Manager", "Player", "Pos", "Games", "Total Pts"],
        D.bestPlayerSeasons,
        (s, i) => [
          cell("rank", i + 1),
          cell("season", s.season),
          cell("name", s.manager),
          cell("player", s.player_name),
          cell("pos", s.played_position),
          cell("", s.games_played),
          cell("points", pts(s.total_points))
        ].join("")
      ));
    }

    if (hasRows(D.topTeamGames)) {
      section.append($("h3", null, "🏅 Highest Team Scores (Single Game)"));
      section.append(teamScoreTable(D.topTeamGames));
    }

    if (hasRows(D.bottomTeamGames)) {
      section.append($("h3", null, "💀 Lowest Team Scores (Single Game)"));
      section.append(teamScoreTable(D.bottomTeamGames));
    }
  });
}

// ---------------------------------------------------------------- player awards

function renderIronMan() {
  addSection("🛡️ Iron Man Award (Most Games Started)", D.ironMan, (section, players) => {
    const list = $("div", "ironman-list");
    players.forEach((p, i) => {
      const item = $("div", "ironman-item");
      item.innerHTML = `
        <div class="rank">${i + 1}</div>
        <div class="info">
          <div class="player">${p.player_name}</div>
          <div class="meta">${p.manager} • ${p.played_position} • ${p.first_season}–${p.last_season}</div>
        </div>
        <div class="games">${p.games_started}</div>
      `;
      list.append(item);
    });
    section.append(list);
  });
}

function renderPlayerLoyalty() {
  addSection("🤝 Player Loyalty (Same Manager, 2+ Seasons)", D.playerLoyalty, (section, players) => {
    const grid = $("div", "loyalty-grid");
    players.forEach(p => {
      const card = $("div", "loyalty-card");
      card.innerHTML = `
        <div class="player-name">${p.player_name} <span class="badge turf">${p.seasons} Seasons</span></div>
        <div class="player-meta">${p.manager} • ${p.played_position} • ${p.first_season}–${p.last_season}</div>
        ${loyaltyStat("Games", p.total_games)}
        ${loyaltyStat("Total Pts", pts(p.total_points))}
        ${loyaltyStat("Avg/Game", pts(p.avg_points))}
      `;
      grid.append(card);
    });
    section.append(grid);
  });
}

// ---------------------------------------------------------------- league extremes

function renderAllTimeExtremes() {
  addSection("🌍 All-Time League Extremes", D.allTimeExtremes, (section, extremes) => {
    const grid = $("div", "alltime-extreme");
    extremes.forEach(e => {
      const isBlowout = e.type === "biggest_blowout";
      const card = $("div", "alltime-card" + (isBlowout ? " blowout" : " closest"));
      card.innerHTML = `
        <div class="icon">${isBlowout ? "💥" : "📏"}</div>
        <div class="title">${isBlowout ? "Biggest Blowout" : "Closest Game"}</div>
        <div class="matchup">${e.winningmanager} def. ${e.losingmanager}</div>
        <div class="score">${pts(e.winningpoints)} – ${pts(e.losingpoints)}</div>
        <div class="diff">${pts(e.pointdiff)}</div>
        <div style="font-size:13px;color:var(--muted);margin-top:8px;">${e.season} Season, Week ${e.week}</div>
      `;
      grid.append(card);
    });
    section.append(grid);
  });
}

function renderRivalryTrophies() {
  addSection("🏆 Rivalry Trophies (Head-to-Head Series)", D.rivalryTrophies, (section, rivalries) => {
    const grid = $("div", "rivalry-grid");
    rivalries.forEach(r => {
      const leader = r.win_pct > 50 ? r.winningmanager : r.losingmanager;
      const leaderPct = r.win_pct > 50 ? r.win_pct : 100 - r.win_pct;
      const card = $("div", "rivalry-card");
      card.innerHTML = `
        <div class="matchup">
          <span class="winner">${r.winningmanager}</span>
          <span style="color:var(--muted);"> leads </span>
          <span class="loser">${r.losingmanager}</span>
          <span style="color:var(--muted); margin-left:4px;">${r.wins}–${r.losses}</span>
        </div>
        <div class="stats">
          <div class="stat">
            <div class="stat-value">${r.total_games}</div>
            <div class="stat-label">Meetings</div>
          </div>
          <div class="stat">
            <div class="stat-value">${r.wins}–${r.losses}</div>
            <div class="stat-label">Series</div>
          </div>
          <div class="stat pct">
            <div class="stat-value">${leaderPct}%</div>
            <div class="stat-label">${leader}'s Win %</div>
          </div>
        </div>
      `;
      grid.append(card);
    });
    section.append(grid);
  });
}

// ---------------------------------------------------------------- standings

function renderSeasonStandings() {
  addSection("📈 Season-by-Season Standings", D.seasonStandings, (section, rows) => {
    const bySeason = groupBy(rows, "season");
    newestFirst(bySeason).forEach(season => {
      const block = $("div", "season-block");
      block.append($("h3", null, season + " Season"));
      block.append(dataTable(
        "season-table",
        ["#", "Manager", "Record", "Points For"],
        bySeason[season],
        s => [
          cell("rank" + (isChampion(s) ? " champ" : ""), s.rank),
          cell("name", s.manager),
          cell("record", `${s.wins}-${s.losses}`),
          cell("points", pts(s.points_for))
        ].join(""),
        s => isChampion(s) ? "champ" : null
      ));
      section.append(block);
    });
  });
}

/** Biggest blowout / closest game for one week, as a pair of cards. */
function weeklyExtremesGrid(w) {
  const card = (kind, label, winner, loser, winnerPoints, loserPoints, margin) => `
      <div class="extreme-card ${kind}">
        <div class="label">${label}</div>
        <div class="matchup">${winner} def. ${loser}</div>
        <div class="score">${pts(winnerPoints)} – ${pts(loserPoints)}</div>
        <div class="diff">Margin: ${pts(margin)}</div>
      </div>`;

  const grid = $("div", "week-extremes");
  grid.innerHTML = `
    ${card("blowout", "Biggest Blowout", w.bb_winner, w.bb_loser, w.bb_wp, w.bb_lp, w.biggest_blowout_diff)}
    ${card("nailbiter", "Closest Game", w.cg_winner, w.cg_loser, w.cg_wp, w.cg_lp, w.closest_diff)}
  `;
  return grid;
}

/** Collapsed list of every week's extremes, shown at the very bottom of the page. */
function renderWeeklyExtremes() {
  if (!hasRows(D.weeklyExtremes)) return;
  const details = accordion(`📅 Weekly Blowouts & Nail-Biters (${D.weeklyExtremes.length} weeks)`);
  const section = $("section", "section");
  const bySeason = groupBy(D.weeklyExtremes, "season");
  newestFirst(bySeason).forEach(season => {
    const weeks = bySeason[season];
    section.append($("h4", null, season + " Season"));
    weeks.forEach(w => section.append(weeklyExtremesGrid(w)));
  });
  details.append(section);
  app.append(details);
}

// ---------------------------------------------------------------- page

const LORE_KEYS = [
  "champions", "championshipGames", "firstRoundByes", "playoffParticipants",
  "allTimeRecords", "playoffRecords", "biggestPlayerGames", "bestPlayerSeasons",
  "topTeamGames", "bottomTeamGames", "ironMan", "playerLoyalty",
  "weeklyExtremes", "allTimeExtremes", "rivalryTrophies", "seasonStandings"
];

renderChampions();
renderChampionshipGames();
renderFirstRoundByes();
renderPlayoffParticipants();
renderAllTimeRecords();
renderPlayoffRecords();
renderMvpAwards();
renderIronMan();
renderPlayerLoyalty();
renderAllTimeExtremes();
renderRivalryTrophies();
renderSeasonStandings();
renderWeeklyExtremes();

if (LORE_KEYS.every(key => !D[key])) {
  app.append($("p", "empty", "No League Lore data available yet."));
}
""",
}


if __name__ == "__main__":
    main()