# -*- coding: utf-8 -*-
"""
build_weekly_report.py - run the report queries and write a static site into ./site

Pages written:
    site/index.html        matchup history for the current week
    site/parlays.html      parlay hits and misses for the current season
    site/scores.html       all scores from the latest completed week
    site/halloffame.html   league champions, playoff history, all-time records

Usage:
    export DATABASE_URL="postgresql://user:pass@host:5432/postgres"
    python build_weekly_report.py

Requires: pandas, sqlalchemy, psycopg2-binary
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine, text

LEAGUE = "Mercy Fantasy"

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

HISTORY_SQL = text('''
Select season, week, winningmanager, winningpoints, losingmanager, losingpoints, pointdiff
From matchuphistory
Order By season, week
''')

PARLAY_SQL = text('''
Select manager,
sum(case when hit = 'Y' then 1 else 0 end) as parlay_hits,
sum(case when hit = 'N' then 1 else 0 end) as parlay_misses
From transactions.parlays
Where season = (Select season from vw_current_season)
Group By manager
Order By parlay_hits desc
''')

PARLAY_BETS_SQL = text('''
Select season, week, manager, bet, hit
From transactions.parlays
Where season = (Select season from vw_current_season)
Order By week, manager
''')

# Hall of Fame / League Lore SQL queries
CHAMPIONS_SQL = text('''
Select season, propername, team_name
From league_winners
Order By season
''')

CHAMPIONSHIP_GAMES_SQL = text('''
Select season, week, propername, team_name, points, winner
From finals_playoff_matchups
Order By season, week, matchup_id
''')

FIRST_ROUND_BYES_SQL = text('''
Select season, propername, wins, losses, points_for, rank
From first_round_playoff_byes
Order By season, rank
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
With playoff_wins as (
  Select mm.propername, count(*) as wins
  From playoffs_matchups pm
  Join manager_map mm on pm.manager_nickname = mm.manager_nickname
  Where pm.winner = 'true'
  Group By mm.propername
), playoff_losses as (
  Select mm.propername, count(*) as losses
  From playoffs_matchups pm
  Join manager_map mm on pm.manager_nickname = mm.manager_nickname
  Where pm.winner = 'false'
  Group By mm.propername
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
  coalesce(w.propername, l.propername, a.propername, c.propername) as propername,
  coalesce(w.wins, 0) as wins,
  coalesce(l.losses, 0) as losses,
  coalesce(a.appearances, 0) as appearances,
  coalesce(c.championships, 0) as championships
From playoff_wins w
Full Join playoff_losses l on w.propername = l.propername
Full Join playoff_appearances a on coalesce(w.propername, l.propername) = a.propername
Full Join championships c on coalesce(w.propername, l.propername, a.propername) = c.propername
Order By wins desc, championships desc
''')

# MVP Awards
BIGGEST_PLAYER_GAME_SQL = text('''
Select r.season, r.week, mm.propername as manager, r.player_name, r.played_position, 
       r.points, r.team_name
From player_info.detailed_roster r
Join manager_map mm on r.manager_guid = mm.manager_guid
Where r.played_position NOT IN ('BN', 'IR', 'K', 'DEF')
Order By r.points DESC
Limit 10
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

TOP_TEAM_GAMES_SQL = text('''
Select season, week, manager, team_name, points
From (
  Select m.season, m.week, mm.propername as manager, m.team_name, m.points,
         ROW_NUMBER() OVER (PARTITION BY m.season, m.week, m.team_name ORDER BY m.points DESC) as rn
  From manager_info.matchups m
  Join manager_map mm ON m.manager_nickname = mm.manager_nickname
) t
Where rn = 1
Order By points DESC
Limit 3
''')

BOTTOM_TEAM_GAMES_SQL = text('''
Select season, week, manager, team_name, points
From (
  Select m.season, m.week, mm.propername as manager, m.team_name, m.points,
         ROW_NUMBER() OVER (PARTITION BY m.season, m.week, m.team_name ORDER BY m.points DESC) as rn
  From manager_info.matchups m
  Join manager_map mm ON m.manager_nickname = mm.manager_nickname
) t
Where rn = 1
Order By points ASC
Limit 3
''')

# Iron Man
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

# Player Loyalty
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

# Weekly blowouts and closest games
WEEKLY_EXTREMES_SQL = text('''
Select mh.season, mh.week,
       MAX(mh.pointdiff) as biggest_blowout_diff,
       MAX(CASE WHEN mh.pointdiff = (SELECT MAX(pointdiff) FROM matchuphistory mh2 WHERE mh2.season = mh.season AND mh2.week = mh.week) 
             THEN mh.winningmanager END) as bb_winner,
       MAX(CASE WHEN mh.pointdiff = (SELECT MAX(pointdiff) FROM matchuphistory mh2 WHERE mh2.season = mh.season AND mh2.week = mh.week) 
             THEN mh.losingmanager END) as bb_loser,
       MAX(CASE WHEN mh.pointdiff = (SELECT MAX(pointdiff) FROM matchuphistory mh2 WHERE mh2.season = mh.season AND mh2.week = mh.week) 
             THEN mh.winningpoints END) as bb_wp,
       MAX(CASE WHEN mh.pointdiff = (SELECT MAX(pointdiff) FROM matchuphistory mh2 WHERE mh2.season = mh.season AND mh2.week = mh.week) 
             THEN mh.losingpoints END) as bb_lp,
       MIN(mh.pointdiff) as closest_diff,
       MAX(CASE WHEN mh.pointdiff = (SELECT MIN(pointdiff) FROM matchuphistory mh2 WHERE mh2.season = mh.season AND mh2.week = mh.week) 
             THEN mh.winningmanager END) as cg_winner,
       MAX(CASE WHEN mh.pointdiff = (SELECT MIN(pointdiff) FROM matchuphistory mh2 WHERE mh2.season = mh.season AND mh2.week = mh.week) 
             THEN mh.losingmanager END) as cg_loser,
       MAX(CASE WHEN mh.pointdiff = (SELECT MIN(pointdiff) FROM matchuphistory mh2 WHERE mh2.season = mh.season AND mh2.week = mh.week) 
             THEN mh.winningpoints END) as cg_wp,
       MAX(CASE WHEN mh.pointdiff = (SELECT MIN(pointdiff) FROM matchuphistory mh2 WHERE mh2.season = mh.season AND mh2.week = mh.week) 
             THEN mh.losingpoints END) as cg_lp
From matchuphistory mh
Group By mh.season, mh.week
Order By mh.season, mh.week
''')

# All-time extremes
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
Where mh.pointdiff = (SELECT MIN(pointdiff) FROM matchuphistory WHERE pointdiff > 0);
''')

# Rivalry trophies
RIVALRY_TROPHIES_SQL = text('''
Select lr.winningmanager, lr.losingmanager, lr.wins, lr.losses,
       (lr.wins + lr.losses) as total_games,
       ROUND(lr.wins::numeric / (lr.wins + lr.losses) * 100, 1) as win_pct
From lifetimerecord lr
Where lr.wins + lr.losses >= 4
Order By (lr.wins + lr.losses) DESC, win_pct DESC
Limit 20
''')

# Season standings
SEASON_STANDINGS_SQL = text('''
Select h.season, h.propername as manager, h.wins, h.losses, h.points_for, h.rank
From historical_standings h
Order By h.season, h.rank
''')


def to_records(df):
    return json.loads(df.to_json(orient="records"))


def fetch_matchups(conn):
    df = pd.read_sql(MATCHUP_SQL, con=conn)
    df = df.drop_duplicates(subset=["projectedwinningmanager", "projectedlosingmanager"])
    matchups = to_records(df)
    history = to_records(pd.read_sql(HISTORY_SQL, con=conn))
    by_pair = {}
    for g in history:
        pair = frozenset((g["winningmanager"], g["losingmanager"]))
        by_pair.setdefault(pair, []).append(g)
    for m in matchups:
        pair = frozenset((m["projectedwinningmanager"], m["projectedlosingmanager"]))
        m["games"] = by_pair.get(pair, [])
    return matchups


def fetch_parlays(conn):
    parlays = to_records(pd.read_sql(PARLAY_SQL, con=conn))
    bets = to_records(pd.read_sql(PARLAY_BETS_SQL, con=conn))
    by_manager = {}
    for b in bets:
        by_manager.setdefault(b["manager"], []).append(b)
    for p in parlays:
        p["bets"] = by_manager.get(p["manager"], [])
    return parlays


def fetch_weekly_scores(conn):
    sql = text("""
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
    """)
    return to_records(pd.read_sql(sql, con=conn))


def fetch_champions(conn):
    return to_records(pd.read_sql(CHAMPIONS_SQL, con=conn))


def fetch_championship_games(conn):
    return to_records(pd.read_sql(CHAMPIONSHIP_GAMES_SQL, con=conn))


def fetch_first_round_byes(conn):
    return to_records(pd.read_sql(FIRST_ROUND_BYES_SQL, con=conn))


def fetch_playoff_participants(conn):
    return to_records(pd.read_sql(PLAYOFF_PARTICIPANTS_SQL, con=conn))


def fetch_all_time_records(conn):
    return to_records(pd.read_sql(ALL_TIME_RECORDS_SQL, con=conn))


def fetch_playoff_records(conn):
    return to_records(pd.read_sql(PLAYOFF_RECORDS_SQL, con=conn))


def fetch_biggest_player_games(conn):
    return to_records(pd.read_sql(BIGGEST_PLAYER_GAME_SQL, con=conn))


def fetch_best_player_seasons(conn):
    return to_records(pd.read_sql(BEST_PLAYER_SEASON_SQL, con=conn))


def fetch_top_team_games(conn):
    return to_records(pd.read_sql(TOP_TEAM_GAMES_SQL, con=conn))


def fetch_bottom_team_games(conn):
    return to_records(pd.read_sql(BOTTOM_TEAM_GAMES_SQL, con=conn))


def fetch_iron_man(conn):
    return to_records(pd.read_sql(IRON_MAN_SQL, con=conn))


def fetch_player_loyalty(conn):
    return to_records(pd.read_sql(PLAYER_LOYALTY_SQL, con=conn))


def fetch_weekly_extremes(conn):
    return to_records(pd.read_sql(WEEKLY_EXTREMES_SQL, con=conn))


def fetch_all_time_extremes(conn):
    return to_records(pd.read_sql(ALL_TIME_EXTREMES_SQL, con=conn))


def fetch_rivalry_trophies(conn):
    return to_records(pd.read_sql(RIVALRY_TROPHIES_SQL, con=conn))


def fetch_season_standings(conn):
    return to_records(pd.read_sql(SEASON_STANDINGS_SQL, con=conn))


# ---------------------------------------------------------------- page shell

TEMPLATE = """<!doctype html>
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

* { box-sizing: border-box; }
body { margin: 0; background: var(--paper); color: var(--ink); font: 17px/1.5 var(--body); }
main { max-width: 880px; margin: 0 auto; padding: 48px 20px 72px; }
header { border-bottom: 4px solid var(--gold); padding-bottom: 16px; margin-bottom: 8px; }
h1 { margin: 0; font: 700 clamp(44px, 11vw, 84px)/0.95 var(--display); letter-spacing: -0.01em; }
header p { margin: 8px 0 0; color: var(--muted); }
.header-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 16px; margin-top: 16px; }
nav { display: flex; gap: 20px; font-weight: 500; flex-wrap: wrap; }
nav a { color: var(--muted); text-decoration: none; padding-bottom: 2px; border-bottom: 2px solid transparent; }
nav a:hover { color: var(--ink); }
nav a[aria-current] { color: var(--ink); border-bottom-color: var(--turf); }

/* Theme toggle button */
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
html[data-theme="dark"] .theme-toggle .sun { display: inline; }
html[data-theme="dark"] .theme-toggle .moon { display: none; }

/* ===== ORIGINAL PAGE STYLES (Matchups, Scores, Parlays) ===== */
.matchup { padding: 32px 0; border-bottom: 1px solid var(--rule); }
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

/* ===== HALL OF FAME / LEAGUE LORE STYLES ===== */
.section { margin-top: 56px; }
.section h2 { margin: 0 0 20px; font: 700 clamp(30px, 6vw, 44px)/1.05 var(--display); color: var(--ink); display: flex; align-items: center; gap: 12px; }
.section h2::before { content: ""; width: 6px; height: 100%; background: var(--gold); border-radius: 3px; }
.section h3 { margin: 28px 0 14px; font: 600 22px/1.2 var(--display); color: var(--turf); }

/* Champion cards */
.champion { display: grid; grid-template-columns: 90px 1fr; gap: 24px; align-items: center; padding: 28px; background: linear-gradient(90deg, color-mix(in srgb, var(--gold) 12%, var(--paper)), var(--paper)); border-left: 6px solid var(--gold); margin-bottom: 20px; border-radius: 0 12px 12px 0; transition: transform 0.2s, box-shadow 0.2s; }
.champion:hover { transform: translateX(4px); box-shadow: 0 8px 24px color-mix(in srgb, var(--gold) 25%, transparent); }
.champion .season { font: 700 56px/1 var(--display); color: var(--gold); text-align: center; text-shadow: 0 2px 8px color-mix(in srgb, var(--gold) 30%, transparent); }
.champion .info { display: flex; flex-direction: column; gap: 6px; }
.champion .name { font: 700 clamp(30px, 6vw, 40px)/1.1 var(--display); }
.champion .name .trophy { font-size: 1.1em; margin-left: 8px; vertical-align: -2px; }
.champion .team { color: var(--muted); font-size: 16px; font-weight: 500; }

/* Championship games */
.championship-game { display: grid; grid-template-columns: 1fr auto 1fr; gap: 20px; align-items: center; padding: 22px 0; border-bottom: 1px solid var(--rule); }
.championship-game:last-child { border-bottom: none; }
.championship-game .team { display: flex; flex-direction: column; gap: 4px; }
.championship-game .team.winner { }
.championship-game .team.winner .name { color: var(--turf); }
.championship-game .team .name { font: 700 24px/1.2 var(--display); display: flex; align-items: center; gap: 8px; }
.championship-game .team .score { font-variant-numeric: tabular-nums; font-weight: 600; font-size: 18px; color: var(--ink); }
.championship-game .team .record { font-size: 14px; color: var(--muted); }
.championship-game .vs { color: var(--muted); font-size: 16px; text-align: center; font-weight: 500; letter-spacing: 0.1em; }

/* Tables */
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

/* Record rows */
.record-row { display: grid; grid-template-columns: 52px 1fr auto auto; gap: 16px; align-items: center; padding: 18px 0; border-bottom: 1px solid var(--rule); transition: background 0.2s; }
.record-row:hover { background: color-mix(in srgb, var(--gold) 5%, var(--paper)); }
.record-row .rank { font: 700 40px/1 var(--display); color: var(--gold); text-align: right; }
.record-row .name { font: 700 24px/1.2 var(--display); }
.record-row .stats { display: flex; gap: 20px; align-items: baseline; font-size: 15px; }
.record-row .stat { display: flex; flex-direction: column; gap: 3px; }
.record-row .stat-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.08em; }
.record-row .stat-value { font-variant-numeric: tabular-nums; font-weight: 600; }
.record-row .pct { color: var(--turf); font-weight: 700; }

/* Accordion */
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

/* Season standings */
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

/* Rivalry cards */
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

/* Weekly extremes */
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

/* All-time extremes */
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

/* Player loyalty */
.loyalty-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 14px; }
.loyalty-card { padding: 18px; background: var(--paper); border: 1px solid var(--rule); border-radius: 10px; border-left: 4px solid var(--turf); }
.loyalty-card .player-name { font: 700 17px/1.3 var(--display); margin-bottom: 4px; }
.loyalty-card .player-meta { display: flex; gap: 12px; font-size: 13px; color: var(--muted); margin-bottom: 8px; }
.loyalty-card .stat-row { display: flex; justify-content: space-between; font-size: 14px; }
.loyalty-card .stat-label { color: var(--muted); }
.loyalty-card .stat-value { font-weight: 600; font-variant-numeric: tabular-nums; }

/* Iron man */
.ironman-list { display: grid; gap: 12px; }
.ironman-item { display: grid; grid-template-columns: 48px 1fr auto; gap: 16px; align-items: center; padding: 14px 16px; background: var(--paper); border: 1px solid var(--rule); border-radius: 10px; border-left: 4px solid var(--gold); }
.ironman-item .rank { font: 700 28px/1 var(--display); color: var(--gold); text-align: right; }
.ironman-item .info { display: flex; flex-direction: column; gap: 3px; }
.ironman-item .player { font: 600 16px/1.3 var(--body); }
.ironman-item .meta { font-size: 13px; color: var(--muted); }
.ironman-item .games { font: 700 22px/1 var(--display); color: var(--turf); text-align: right; }

/* Badges */
.badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; }
.badge.gold { background: var(--gold); color: var(--ink); }
.badge.turf { background: var(--turf); color: var(--paper); }
.badge.muted { background: var(--rule); color: var(--muted); }

/* Responsive */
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
const D = __DATA__;
const $ = (tag, cls, txt) => { const e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; };
const pts = n => String(Number(Number(n).toFixed(2)));
const app = document.getElementById("app");

/* ============================================================
   THEME TOGGLE
============================================================ */
(function() {
  const toggle = document.querySelector('.theme-toggle');
  if (!toggle) return;
  
  // Get saved theme or default to system preference
  const saved = localStorage.getItem('theme');
  const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
  const initial = saved || (prefersDark ? 'dark' : 'light');
  document.documentElement.setAttribute('data-theme', initial);
  
  toggle.addEventListener('click', () => {
    const current = document.documentElement.getAttribute('data-theme');
    const next = current === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    localStorage.setItem('theme', next);
  });
  
  // Listen for system preference changes (only if user hasn't set a preference)
  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', e => {
    if (!localStorage.getItem('theme')) {
      document.documentElement.setAttribute('data-theme', e.matches ? 'dark' : 'light');
    }
  });
})();

/* ============================================================
   LEAGUE CHAMPIONS
============================================================ */
if (D.champions && D.champions.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🏆 League Champions"));
  D.champions.forEach(c => {
    const card = $("div", "champion");
    card.innerHTML = `
      <div class="season">${c.season}</div>
      <div class="info">
        <div class="name">${c.propername} <span class="trophy">🏆</span></div>
        <div class="team">${c.team_name}</div>
      </div>
    `;
    sec.append(card);
  });
  app.append(sec);
}

/* ============================================================
   CHAMPIONSHIP GAMES
============================================================ */
if (D.championshipGames && D.championshipGames.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🏈 Championship Games"));
  const bySeason = {};
  D.championshipGames.forEach(g => {
    if (!bySeason[g.season]) bySeason[g.season] = [];
    bySeason[g.season].push(g);
  });
  Object.keys(bySeason).sort((a,b) => b-a).forEach(season => {
    const games = bySeason[season];
    sec.append($("h3", null, season + " Season"));
    games.forEach(g => {
      const winner = g.winner === "true" ? g : games.find(x => x !== g && x.winner === "true");
      const loser = g.winner === "false" ? g : games.find(x => x !== g && x.winner === "false");
      if (!winner || !loser) return;
      const row = $("div", "championship-game");
      row.innerHTML = `
        <div class="team winner">
          <div class="name">${winner.propername} <span class="trophy">🏆</span></div>
          <div class="score">${pts(winner.points)} pts</div>
          <div class="record">${winner.team_name}</div>
        </div>
        <div class="vs">vs</div>
        <div class="team">
          <div class="name">${loser.propername} <span class="trophy-runner">🥈</span></div>
          <div class="score">${pts(loser.points)} pts</div>
          <div class="record">${loser.team_name}</div>
        </div>
      `;
      sec.append(row);
    });
  });
  app.append(sec);
}

/* ============================================================
   REGULAR SEASON CHAMPIONS (1st Round Byes)
============================================================ */
if (D.firstRoundByes && D.firstRoundByes.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🥇 Regular Season Champions (1st-Round Byes)"));
  const table = $("table", "award-table");
  table.innerHTML = `
    <thead><tr>
      <th>#</th><th>Season</th><th>Manager</th><th>Record</th><th>Points For</th><th>Seed</th>
    </tr></thead>
  `;
  const body = $("tbody");
  D.firstRoundByes.forEach(b => {
    const row = $("tr", "bye");
    row.innerHTML = `
      <td class="rank">${b.rank}</td>
      <td class="season">${b.season}</td>
      <td class="name">${b.propername}</td>
      <td>${b.wins}-${b.losses}</td>
      <td class="points">${pts(b.points_for)}</td>
      <td>#${b.rank}</td>
    `;
    body.append(row);
  });
  table.append(body);
  sec.append(table);
  app.append(sec);
}

/* ============================================================
   PLAYOFF APPEARANCES BY SEASON
============================================================ */
if (D.playoffParticipants && D.playoffParticipants.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "📋 Playoff Appearances by Season"));
  const bySeason = {};
  D.playoffParticipants.forEach(p => {
    if (!bySeason[p.season]) bySeason[p.season] = [];
    bySeason[p.season].push(p);
  });
  Object.keys(bySeason).sort((a,b) => b-a).forEach(season => {
    const participants = bySeason[season].sort((a,b) => a.rank - b.rank);
    const details = $("details", "accordion");
    details.innerHTML = `<summary>${season} Season (${participants.length} teams)</summary>`;
    const list = $("ul", "accordion-list");
    participants.forEach(p => {
      const isBye = p.rank <= 2;
      const isChamp = p.rank === 1;
      const li = $("li");
      li.innerHTML = `
        <span class="seed">#${p.rank}${isBye ? ' (bye)' : ''}</span>
        <span class="participants">
          <span class="participant${isBye ? ' bye' : ''}${isChamp ? ' champ' : ''}">
            ${p.propername} (${p.wins}-${p.losses})
          </span>
        </span>
      `;
      list.append(li);
    });
    details.append(list);
    sec.append(details);
  });
  app.append(sec);
}

/* ============================================================
   ALL-TIME RECORDS (REGULAR SEASON)
============================================================ */
if (D.allTimeRecords && D.allTimeRecords.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "📊 All-Time Records (Regular Season)"));
  D.allTimeRecords.forEach((r, i) => {
    const row = $("div", "record-row");
    row.innerHTML = `
      <div class="rank">${i + 1}</div>
      <div class="name">${r.propername}</div>
      <div class="stats">
        <div class="stat"><span class="stat-label">W</span><span class="stat-value">${r.wins}</span></div>
        <div class="stat"><span class="stat-label">L</span><span class="stat-value">${r.losses}</span></div>
        <div class="stat"><span class="stat-label">PCT</span><span class="stat-value pct">${Number(r.win_percentage).toFixed(3)}</span></div>
      </div>
    `;
    sec.append(row);
  });
  app.append(sec);
}

/* ============================================================
   PLAYOFF RECORDS
============================================================ */
if (D.playoffRecords && D.playoffRecords.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "⚔️ All-Time Playoff Records"));
  D.playoffRecords.forEach((r, i) => {
    const row = $("div", "record-row");
    row.innerHTML = `
      <div class="rank">${i + 1}</div>
      <div class="name">${r.propername}</div>
      <div class="stats">
        <div class="stat"><span class="stat-label">W</span><span class="stat-value">${r.wins}</span></div>
        <div class="stat"><span class="stat-label">L</span><span class="stat-value">${r.losses}</span></div>
        <div class="stat"><span class="stat-label">Apps</span><span class="stat-value">${r.appearances}</span></div>
        <div class="stat"><span class="stat-label">Chips</span><span class="stat-value">${r.championships}</span></div>
      </div>
    `;
    sec.append(row);
  });
  app.append(sec);
}

/* ============================================================
   MVP AWARDS
============================================================ */
if (D.biggestPlayerGames && D.biggestPlayerGames.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "⚡ MVP Awards"));
  
  /* Biggest Single-Game Player Performance */
  sec.append($("h3", null, "Biggest Single-Game Player Performances"));
  let table = $("table", "award-table");
  table.innerHTML = `
    <thead><tr>
      <th>#</th><th>Season</th><th>Week</th><th>Manager</th><th>Player</th><th>Pos</th><th>Points</th>
    </tr></thead>
  `;
  let body = $("tbody");
  D.biggestPlayerGames.forEach((g, i) => {
    const row = $("tr");
    row.innerHTML = `
      <td class="rank">${i + 1}</td>
      <td class="season">${g.season}</td>
      <td class="season">Wk ${g.week}</td>
      <td class="name">${g.manager}</td>
      <td class="player">${g.player_name}</td>
      <td class="pos">${g.played_position}</td>
      <td class="points">${pts(g.points)}</td>
    `;
    body.append(row);
  });
  table.append(body);
  sec.append(table);

  /* Best Player Seasons */
  if (D.bestPlayerSeasons && D.bestPlayerSeasons.length) {
    sec.append($("h3", null, "Best Player Seasons (Total Points)"));
    table = $("table", "award-table");
    table.innerHTML = `
      <thead><tr>
        <th>#</th><th>Season</th><th>Manager</th><th>Player</th><th>Pos</th><th>Games</th><th>Total Pts</th>
      </tr></thead>
    `;
    body = $("tbody");
    D.bestPlayerSeasons.forEach((s, i) => {
      const row = $("tr");
      row.innerHTML = `
        <td class="rank">${i + 1}</td>
        <td class="season">${s.season}</td>
        <td class="name">${s.manager}</td>
        <td class="player">${s.player_name}</td>
        <td class="pos">${s.played_position}</td>
        <td>${s.games_played}</td>
        <td class="points">${pts(s.total_points)}</td>
      `;
      body.append(row);
    });
    table.append(body);
    sec.append(table);
  }

  /* Top 3 Team Games */
  if (D.topTeamGames && D.topTeamGames.length) {
    sec.append($("h3", null, "🏅 Highest Team Scores (Single Game)"));
    table = $("table", "award-table");
    table.innerHTML = `
      <thead><tr>
        <th>#</th><th>Season</th><th>Week</th><th>Manager</th><th>Team</th><th>Points</th>
      </tr></thead>
    `;
    body = $("tbody");
    D.topTeamGames.forEach((g, i) => {
      const row = $("tr");
      row.innerHTML = `
        <td class="rank">${i + 1}</td>
        <td class="season">${g.season}</td>
        <td class="season">Wk ${g.week}</td>
        <td class="name">${g.manager}</td>
        <td>${g.team_name}</td>
        <td class="points">${pts(g.points)}</td>
      `;
      body.append(row);
    });
    table.append(body);
    sec.append(table);
  }

  /* Bottom 3 Team Games */
  if (D.bottomTeamGames && D.bottomTeamGames.length) {
    sec.append($("h3", null, "💀 Lowest Team Scores (Single Game)"));
    table = $("table", "award-table");
    table.innerHTML = `
      <thead><tr>
        <th>#</th><th>Season</th><th>Week</th><th>Manager</th><th>Team</th><th>Points</th>
      </tr></thead>
    `;
    body = $("tbody");
    D.bottomTeamGames.forEach((g, i) => {
      const row = $("tr");
      row.innerHTML = `
        <td class="rank">${i + 1}</td>
        <td class="season">${g.season}</td>
        <td class="season">Wk ${g.week}</td>
        <td class="name">${g.manager}</td>
        <td>${g.team_name}</td>
        <td class="points">${pts(g.points)}</td>
      `;
      body.append(row);
    });
    table.append(body);
    sec.append(table);
  }

  app.append(sec);
}

/* ============================================================
   IRON MAN AWARD
============================================================ */
if (D.ironMan && D.ironMan.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🛡️ Iron Man Award (Most Games Started)"));
  const list = $("div", "ironman-list");
  D.ironMan.forEach((p, i) => {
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
  sec.append(list);
  app.append(sec);
}

/* ============================================================
   PLAYER LOYALTY (Same Manager, Multiple Seasons)
============================================================ */
if (D.playerLoyalty && D.playerLoyalty.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🤝 Player Loyalty (Same Manager, 2+ Seasons)"));
  const grid = $("div", "loyalty-grid");
  D.playerLoyalty.forEach(p => {
    const card = $("div", "loyalty-card");
    card.innerHTML = `
      <div class="player-name">${p.player_name} <span class="badge turf">${p.seasons} Seasons</span></div>
      <div class="player-meta">${p.manager} • ${p.played_position} • ${p.first_season}–${p.last_season}</div>
      <div class="stat-row">
        <span class="stat-label">Games</span>
        <span class="stat-value">${p.total_games}</span>
      </div>
      <div class="stat-row">
        <span class="stat-label">Total Pts</span>
        <span class="stat-value">${pts(p.total_points)}</span>
      </div>
      <div class="stat-row">
        <span class="stat-label">Avg/Game</span>
        <span class="stat-value">${pts(p.avg_points)}</span>
      </div>
    `;
    grid.append(card);
  });
  sec.append(grid);
  app.append(sec);
}

/* ============================================================
   WEEKLY BLOWOUTS & NAIL-BITERS
============================================================ */
if (D.weeklyExtremes && D.weeklyExtremes.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "📅 Weekly Blowouts & Nail-Biters"));
  
  D.weeklyExtremes.forEach(w => {
    const details = $("details", "accordion");
    details.innerHTML = `<summary>${w.season} Season – Week ${w.week}</summary>`;
    const grid = $("div", "week-extremes");
    grid.innerHTML = `
      <div class="extreme-card blowout">
        <div class="label">Biggest Blowout</div>
        <div class="matchup">${w.bb_winner} def. ${w.bb_loser}</div>
        <div class="score">${pts(w.bb_wp)} – ${pts(w.bb_lp)}</div>
        <div class="diff">Margin: ${pts(w.biggest_blowout_diff)}</div>
      </div>
      <div class="extreme-card nailbiter">
        <div class="label">Closest Game</div>
        <div class="matchup">${w.cg_winner} def. ${w.cg_loser}</div>
        <div class="score">${pts(w.cg_wp)} – ${pts(w.cg_lp)}</div>
        <div class="diff">Margin: ${pts(w.closest_diff)}</div>
      </div>
    `;
    details.append(grid);
    sec.append(details);
  });
  app.append(sec);
}

/* ============================================================
   ALL-TIME EXTREMES
============================================================ */
if (D.allTimeExtremes && D.allTimeExtremes.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🌍 All-Time League Extremes"));
  const grid = $("div", "alltime-extreme");
  D.allTimeExtremes.forEach(e => {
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
  sec.append(grid);
  app.append(sec);
}

/* ============================================================
   RIVALRY TROPHIES
============================================================ */
if (D.rivalryTrophies && D.rivalryTrophies.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🏆 Rivalry Trophies (Head-to-Head Series)"));
  const grid = $("div", "rivalry-grid");
  D.rivalryTrophies.forEach(r => {
    const card = $("div", "rivalry-card");
    const leader = r.win_pct > 50 ? r.winningmanager : r.losingmanager;
    const leaderPct = r.win_pct > 50 ? r.win_pct : 100 - r.win_pct;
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
  sec.append(grid);
  app.append(sec);
}

/* ============================================================
   SEASON-BY-SEASON STANDINGS
============================================================ */
if (D.seasonStandings && D.seasonStandings.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "📈 Season-by-Season Standings"));
  
  const bySeason = {};
  D.seasonStandings.forEach(s => {
    if (!bySeason[s.season]) bySeason[s.season] = [];
    bySeason[s.season].push(s);
  });
  
  Object.keys(bySeason).sort((a,b) => b-a).forEach(season => {
    const standings = bySeason[season];
    const block = $("div", "season-block");
    block.append($("h3", null, season + " Season"));
    const table = $("table", "season-table");
    table.innerHTML = `
      <thead><tr>
        <th>#</th><th>Manager</th><th>Record</th><th>Points For</th>
      </tr></thead>
    `;
    const body = $("tbody");
    standings.forEach(s => {
      const row = $("tr" + (s.rank === 1 ? " champ" : ""));
      row.innerHTML = `
        <td class="rank${s.rank === 1 ? ' champ' : ''}">${s.rank}</td>
        <td class="name">${s.manager}</td>
        <td class="record">${s.wins}-${s.losses}</td>
        <td class="points">${pts(s.points_for)}</td>
      `;
      body.append(row);
    });
    table.append(body);
    block.append(table);
    sec.append(block);
  });
  app.append(sec);
}

/* ============================================================
   FALLBACK
============================================================ */
if (!D.champions && !D.championshipGames && !D.firstRoundByes && !D.playoffParticipants && 
    !D.allTimeRecords && !D.playoffRecords && !D.biggestPlayerGames && !D.bestPlayerSeasons &&
    !D.topTeamGames && !D.bottomTeamGames && !D.ironMan && !D.playerLoyalty && 
    !D.weeklyExtremes && !D.allTimeExtremes && !D.rivalryTrophies && !D.seasonStandings) {
  app.append($("p", "empty", "No League Lore data available yet."));
}

</script>
</body>
</html>
"""

MATCHUPS_JS = """
function game(label, diff, winner, loser, wp, lp, wk, season) {
  const g = $("div", "game");
  g.append(
    $("h4", null, label),
    $("div", "margin", pts(diff)),
    $("p", null, winner + " beat " + loser + " " + pts(wp) + " to " + pts(lp)),
    $("p", "when", "Week " + wk + ", " + season + " season")
  );
  return g;
}

function matchup(m) {
  const A = m.projectedwinningmanager, B = m.projectedlosingmanager;
  const el = $("article", "matchup");

  const teams = $("div", "teams");
  const a = $("div", "name", A);
  a.append($("span", "tag", "Projected winner"));
  teams.append(a, $("div", "vs", "vs"), $("div", "name b", B));
  el.append(teams);

  if (m.season_s == null) {
    el.append($("p", "first", "First meeting. These two have not played each other before."));
    return el;
  }

  const w = m.lifetimewins, l = m.lifetimelosses;
  const series = $("div", "series");
  const bar = $("div", "bar");
  if (w + l === 0) {
    bar.append($("span", "none"));
  } else {
    const sa = $("span", "a"); sa.style.flex = w;
    const sb = $("span", "b"); sb.style.flex = l;
    bar.append(sa, sb);
  }
  const line = w > l ? A + " leads the series " + w + "\–" + l
             : l > w ? B + " leads the series " + l + "\–" + w
             : "Series tied " + w + "\–" + l;
  series.append(bar, $("p", null, line));
  el.append(series);

  const ledger = $("div", "ledger");
  ledger.append(
    game("Closest finish", m.smallestpointdifferential, m.winningmanager_s, m.losingmanager_s,
         m.winningpoints_s, m.losingpoints_s, m.week_s, m.season_s),
    game("Biggest blowout", m.largestpointdifferential, m.winningmanager_l, m.losingmanager_l,
         m.winningpoints_l, m.losingpoints_l, m.week_l, m.season_l)
  );
  el.append(ledger);

  const games = m.games || [];
  if (games.length > 0) {
    const d = $("details", "bets");
    d.append($("summary", null, "All meetings (" + games.length + ")"));
    const list = $("ul", "betlist games");
    games.forEach(g => {
      const li = $("li");
      li.append(
        $("span", "wk", g.season + " Wk " + g.week),
        $("span", "bet", g.winningmanager + " beat " + g.losingmanager + " " + pts(g.winningpoints) + " to " + pts(g.losingpoints)),
        $("span", "res", pts(g.pointdiff))
      );
      list.append(li);
    });
    d.append(list);
    el.append(d);
  }
  return el;
}

if (D.matchups.length === 0) {
  app.append($("p", "empty", "No matchups yet. This page fills in once the current week's matchups are in the database."));
} else {
  D.matchups.forEach(m => app.append(matchup(m)));
}
"""

PARLAYS_JS = """
const rows = D.parlays;
if (rows.length === 0) {
  app.append($("p", "empty", "No parlays recorded this season yet."));
} else {
  const most = Math.max(1, ...rows.map(r => r.parlay_hits + r.parlay_misses));
  let rank = 0, prev = null;
  rows.forEach((r, i) => {
    if (r.parlay_hits !== prev) { rank = i + 1; prev = r.parlay_hits; }
    const h = r.parlay_hits, m = r.parlay_misses, total = h + m;

    const row = $("article", "prow");
    const who = $("div", "who");
    who.append($("div", "name", r.manager));

    const track = $("div", "track");
    track.style.width = Math.max(8, 100 * total / most) + "%";
    const bar = $("div", "bar");
    if (total === 0) {
      bar.append($("span", "none"));
    } else {
      if (h > 0) { const s = $("span", "a"); s.style.flex = h; bar.append(s); }
      if (m > 0) { const s = $("span", "b"); s.style.flex = m; bar.append(s); }
    }
    track.append(bar);

    const summary = total === 0
      ? "No settled parlays"
      : plural(h, "hit", "hits") + ", " + plural(m, "miss", "misses") + " (" + Math.round(100 * h / total) + "% hit rate)";
    who.append(track, $("p", null, summary));

    const bets = r.bets || [];
    if (bets.length > 0) {
      const d = $("details", "bets");
      d.append($("summary", null, "This season's parlays (" + bets.length + ")"));
      const list = $("ul", "betlist");
      bets.forEach(b => {
        const res = b.hit === "Y" ? "hit" : b.hit === "N" ? "miss" : "pending";
        const li = $("li");
        li.append(
          $("span", "wk", b.week == null ? "" : "Wk " + b.week),
          $("span", "bet", b.bet),
          $("span", "res " + res, res === "hit" ? "Hit" : res === "miss" ? "Miss" : "Pending")
        );
        list.append(li);
      });
      d.append(list);
      who.append(d);
    }

    row.append($("div", "rank", rank), who);
    app.append(row);
  });
}
"""

SCORES_JS = """
const rows = D.scores;
if (rows.length === 0) {
  app.append($("p", "empty", "No completed weekly scores are available yet."));
} else {
  const week = rows[0].week, season = rows[0].season;
  const lowest = Math.min(...rows.map(r => Number(r.points)));
  const lastPlace = rows.filter(r => Number(r.points) === lowest);
  const callout = $("section", "score-callout");
  callout.append($("h2", null, "Last place — Week " + week + " (" + season + ")"));
  callout.append($("p", null, "Responsible for next week's parlay"));
  lastPlace.forEach(r => callout.append($("p", null,
    r.manager_nickname + " — " + pts(r.points) + " points")));
  app.append(callout);

  const table = $("table", "score-table");
  const head = $("thead"), header = $("tr");
  ["Manager", "Team", "Points"].forEach((label, index) => {
    const th = $("th", index === 2 ? "points" : null, label);
    th.scope = "col";
    header.append(th);
  });
  head.append(header);
  const body = $("tbody");
  rows.forEach(r => {
    const isLast = Number(r.points) === lowest;
    const row = $("tr", isLast ? "lowest" : null);
    const score = $("td", "points", pts(r.points));
    if (isLast) score.append($("span", "score-badge", "Responsible for next week's parlay"));
    row.append(
      $("td", null, r.manager_nickname || "Unknown manager"),
      $("td", null, r.team_name || ""),
      score
    );
    body.append(row);
  });
  table.append(head, body);
  app.append(table);
}
"""

HALL_OF_FAME_JS = """
/* ============================================================
   LEAGUE CHAMPIONS
============================================================ */
if (D.champions && D.champions.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🏆 League Champions"));
  D.champions.forEach(c => {
    const card = $("div", "champion");
    card.innerHTML = `
      <div class="season">${c.season}</div>
      <div class="info">
        <div class="name">${c.propername} <span class="trophy">🏆</span></div>
        <div class="team">${c.team_name}</div>
      </div>
    `;
    sec.append(card);
  });
  app.append(sec);
}

/* ============================================================
   CHAMPIONSHIP GAMES
============================================================ */
if (D.championshipGames && D.championshipGames.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🏈 Championship Games"));
  const bySeason = {};
  D.championshipGames.forEach(g => {
    if (!bySeason[g.season]) bySeason[g.season] = [];
    bySeason[g.season].push(g);
  });
  Object.keys(bySeason).sort((a,b) => b-a).forEach(season => {
    const games = bySeason[season];
    sec.append($("h3", null, season + " Season"));
    games.forEach(g => {
      const winner = g.winner === "true" ? g : games.find(x => x !== g && x.winner === "true");
      const loser = g.winner === "false" ? g : games.find(x => x !== g && x.winner === "false");
      if (!winner || !loser) return;
      const row = $("div", "championship-game");
      row.innerHTML = `
        <div class="team winner">
          <div class="name">${winner.propername} <span class="trophy">🏆</span></div>
          <div class="score">${pts(winner.points)} pts</div>
          <div class="record">${winner.team_name}</div>
        </div>
        <div class="vs">vs</div>
        <div class="team">
          <div class="name">${loser.propername} <span class="trophy-runner">🥈</span></div>
          <div class="score">${pts(loser.points)} pts</div>
          <div class="record">${loser.team_name}</div>
        </div>
      `;
      sec.append(row);
    });
  });
  app.append(sec);
}

/* ============================================================
   REGULAR SEASON CHAMPIONS (1st Round Byes)
============================================================ */
if (D.firstRoundByes && D.firstRoundByes.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🥇 Regular Season Champions (1st-Round Byes)"));
  const table = $("table", "award-table");
  table.innerHTML = `
    <thead><tr>
      <th>#</th><th>Season</th><th>Manager</th><th>Record</th><th>Points For</th><th>Seed</th>
    </tr></thead>
  `;
  const body = $("tbody");
  D.firstRoundByes.forEach(b => {
    const row = $("tr", "bye");
    row.innerHTML = `
      <td class="rank">${b.rank}</td>
      <td class="season">${b.season}</td>
      <td class="name">${b.propername}</td>
      <td>${b.wins}-${b.losses}</td>
      <td class="points">${pts(b.points_for)}</td>
      <td>#${b.rank}</td>
    `;
    body.append(row);
  });
  table.append(body);
  sec.append(table);
  app.append(sec);
}

/* ============================================================
   PLAYOFF APPEARANCES BY SEASON
============================================================ */
if (D.playoffParticipants && D.playoffParticipants.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "📋 Playoff Appearances by Season"));
  const bySeason = {};
  D.playoffParticipants.forEach(p => {
    if (!bySeason[p.season]) bySeason[p.season] = [];
    bySeason[p.season].push(p);
  });
  Object.keys(bySeason).sort((a,b) => b-a).forEach(season => {
    const participants = bySeason[season].sort((a,b) => a.rank - b.rank);
    const details = $("details", "accordion");
    details.innerHTML = `<summary>${season} Season (${participants.length} teams)</summary>`;
    const list = $("ul", "accordion-list");
    participants.forEach(p => {
      const isBye = p.rank <= 2;
      const isChamp = p.rank === 1;
      const li = $("li");
      li.innerHTML = `
        <span class="seed">#${p.rank}${isBye ? ' (bye)' : ''}</span>
        <span class="participants">
          <span class="participant${isBye ? ' bye' : ''}${isChamp ? ' champ' : ''}">
            ${p.propername} (${p.wins}-${p.losses})
          </span>
        </span>
      `;
      list.append(li);
    });
    details.append(list);
    sec.append(details);
  });
  app.append(sec);
}

/* ============================================================
   ALL-TIME RECORDS (REGULAR SEASON)
============================================================ */
if (D.allTimeRecords && D.allTimeRecords.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "📊 All-Time Records (Regular Season)"));
  D.allTimeRecords.forEach((r, i) => {
    const row = $("div", "record-row");
    row.innerHTML = `
      <div class="rank">${i + 1}</div>
      <div class="name">${r.propername}</div>
      <div class="stats">
        <div class="stat"><span class="stat-label">W</span><span class="stat-value">${r.wins}</span></div>
        <div class="stat"><span class="stat-label">L</span><span class="stat-value">${r.losses}</span></div>
        <div class="stat"><span class="stat-label">PCT</span><span class="stat-value pct">${Number(r.win_percentage).toFixed(3)}</span></div>
      </div>
    `;
    sec.append(row);
  });
  app.append(sec);
}

/* ============================================================
   PLAYOFF RECORDS
============================================================ */
if (D.playoffRecords && D.playoffRecords.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "⚔️ All-Time Playoff Records"));
  D.playoffRecords.forEach((r, i) => {
    const row = $("div", "record-row");
    row.innerHTML = `
      <div class="rank">${i + 1}</div>
      <div class="name">${r.propername}</div>
      <div class="stats">
        <div class="stat"><span class="stat-label">W</span><span class="stat-value">${r.wins}</span></div>
        <div class="stat"><span class="stat-label">L</span><span class="stat-value">${r.losses}</span></div>
        <div class="stat"><span class="stat-label">Apps</span><span class="stat-value">${r.appearances}</span></div>
        <div class="stat"><span class="stat-label">Chips</span><span class="stat-value">${r.championships}</span></div>
      </div>
    `;
    sec.append(row);
  });
  app.append(sec);
}

/* ============================================================
   MVP AWARDS
============================================================ */
if (D.biggestPlayerGames && D.biggestPlayerGames.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "⚡ MVP Awards"));
  
  /* Biggest Single-Game Player Performance */
  sec.append($("h3", null, "Biggest Single-Game Player Performances"));
  let table = $("table", "award-table");
  table.innerHTML = `
    <thead><tr>
      <th>#</th><th>Season</th><th>Week</th><th>Manager</th><th>Player</th><th>Pos</th><th>Points</th>
    </tr></thead>
  `;
  let body = $("tbody");
  D.biggestPlayerGames.forEach((g, i) => {
    const row = $("tr");
    row.innerHTML = `
      <td class="rank">${i + 1}</td>
      <td class="season">${g.season}</td>
      <td class="season">Wk ${g.week}</td>
      <td class="name">${g.manager}</td>
      <td class="player">${g.player_name}</td>
      <td class="pos">${g.played_position}</td>
      <td class="points">${pts(g.points)}</td>
    `;
    body.append(row);
  });
  table.append(body);
  sec.append(table);

  /* Best Player Seasons */
  if (D.bestPlayerSeasons && D.bestPlayerSeasons.length) {
    sec.append($("h3", null, "Best Player Seasons (Total Points)"));
    table = $("table", "award-table");
    table.innerHTML = `
      <thead><tr>
        <th>#</th><th>Season</th><th>Manager</th><th>Player</th><th>Pos</th><th>Games</th><th>Total Pts</th>
      </tr></thead>
    `;
    body = $("tbody");
    D.bestPlayerSeasons.forEach((s, i) => {
      const row = $("tr");
      row.innerHTML = `
        <td class="rank">${i + 1}</td>
        <td class="season">${s.season}</td>
        <td class="name">${s.manager}</td>
        <td class="player">${s.player_name}</td>
        <td class="pos">${s.played_position}</td>
        <td>${s.games_played}</td>
        <td class="points">${pts(s.total_points)}</td>
      `;
      body.append(row);
    });
    table.append(body);
    sec.append(table);
  }

  /* Top 3 Team Games */
  if (D.topTeamGames && D.topTeamGames.length) {
    sec.append($("h3", null, "🏅 Highest Team Scores (Single Game)"));
    table = $("table", "award-table");
    table.innerHTML = `
      <thead><tr>
        <th>#</th><th>Season</th><th>Week</th><th>Manager</th><th>Team</th><th>Points</th>
      </tr></thead>
    `;
    body = $("tbody");
    D.topTeamGames.forEach((g, i) => {
      const row = $("tr");
      row.innerHTML = `
        <td class="rank">${i + 1}</td>
        <td class="season">${g.season}</td>
        <td class="season">Wk ${g.week}</td>
        <td class="name">${g.manager}</td>
        <td>${g.team_name}</td>
        <td class="points">${pts(g.points)}</td>
      `;
      body.append(row);
    });
    table.append(body);
    sec.append(table);
  }

  /* Bottom 3 Team Games */
  if (D.bottomTeamGames && D.bottomTeamGames.length) {
    sec.append($("h3", null, "💀 Lowest Team Scores (Single Game)"));
    table = $("table", "award-table");
    table.innerHTML = `
      <thead><tr>
        <th>#</th><th>Season</th><th>Week</th><th>Manager</th><th>Team</th><th>Points</th>
      </tr></thead>
    `;
    body = $("tbody");
    D.bottomTeamGames.forEach((g, i) => {
      const row = $("tr");
      row.innerHTML = `
        <td class="rank">${i + 1}</td>
        <td class="season">${g.season}</td>
        <td class="season">Wk ${g.week}</td>
        <td class="name">${g.manager}</td>
        <td>${g.team_name}</td>
        <td class="points">${pts(g.points)}</td>
      `;
      body.append(row);
    });
    table.append(body);
    sec.append(table);
  }

  app.append(sec);
}

/* ============================================================
   IRON MAN AWARD
============================================================ */
if (D.ironMan && D.ironMan.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🛡️ Iron Man Award (Most Games Started)"));
  const list = $("div", "ironman-list");
  D.ironMan.forEach((p, i) => {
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
  sec.append(list);
  app.append(sec);
}

/* ============================================================
   PLAYER LOYALTY (Same Manager, Multiple Seasons)
============================================================ */
if (D.playerLoyalty && D.playerLoyalty.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🤝 Player Loyalty (Same Manager, 2+ Seasons)"));
  const grid = $("div", "loyalty-grid");
  D.playerLoyalty.forEach(p => {
    const card = $("div", "loyalty-card");
    card.innerHTML = `
      <div class="player-name">${p.player_name} <span class="badge turf">${p.seasons} Seasons</span></div>
      <div class="player-meta">${p.manager} • ${p.played_position} • ${p.first_season}–${p.last_season}</div>
      <div class="stat-row">
        <span class="stat-label">Games</span>
        <span class="stat-value">${p.total_games}</span>
      </div>
      <div class="stat-row">
        <span class="stat-label">Total Pts</span>
        <span class="stat-value">${pts(p.total_points)}</span>
      </div>
      <div class="stat-row">
        <span class="stat-label">Avg/Game</span>
        <span class="stat-value">${pts(p.avg_points)}</span>
      </div>
    `;
    grid.append(card);
  });
  sec.append(grid);
  app.append(sec);
}

/* ============================================================
   WEEKLY BLOWOUTS & NAIL-BITERS
============================================================ */
if (D.weeklyExtremes && D.weeklyExtremes.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "📅 Weekly Blowouts & Nail-Biters"));
  
  D.weeklyExtremes.forEach(w => {
    const details = $("details", "accordion");
    details.innerHTML = `<summary>${w.season} Season – Week ${w.week}</summary>`;
    const grid = $("div", "week-extremes");
    grid.innerHTML = `
      <div class="extreme-card blowout">
        <div class="label">Biggest Blowout</div>
        <div class="matchup">${w.bb_winner} def. ${w.bb_loser}</div>
        <div class="score">${pts(w.bb_wp)} – ${pts(w.bb_lp)}</div>
        <div class="diff">Margin: ${pts(w.biggest_blowout_diff)}</div>
      </div>
      <div class="extreme-card nailbiter">
        <div class="label">Closest Game</div>
        <div class="matchup">${w.cg_winner} def. ${w.cg_loser}</div>
        <div class="score">${pts(w.cg_wp)} – ${pts(w.cg_lp)}</div>
        <div class="diff">Margin: ${pts(w.closest_diff)}</div>
      </div>
    `;
    details.append(grid);
    sec.append(details);
  });
  app.append(sec);
}

/* ============================================================
   ALL-TIME EXTREMES
============================================================ */
if (D.allTimeExtremes && D.allTimeExtremes.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🌍 All-Time League Extremes"));
  const grid = $("div", "alltime-extreme");
  D.allTimeExtremes.forEach(e => {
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
  sec.append(grid);
  app.append(sec);
}

/* ============================================================
   RIVALRY TROPHIES
============================================================ */
if (D.rivalryTrophies && D.rivalryTrophies.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "🏆 Rivalry Trophies (Head-to-Head Series)"));
  const grid = $("div", "rivalry-grid");
  D.rivalryTrophies.forEach(r => {
    const card = $("div", "rivalry-card");
    const leader = r.win_pct > 50 ? r.winningmanager : r.losingmanager;
    const leaderPct = r.win_pct > 50 ? r.win_pct : 100 - r.win_pct;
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
  sec.append(grid);
  app.append(sec);
}

/* ============================================================
   SEASON-BY-SEASON STANDINGS
============================================================ */
if (D.seasonStandings && D.seasonStandings.length) {
  const sec = $("section", "section");
  sec.append($("h2", null, "📈 Season-by-Season Standings"));
  
  const bySeason = {};
  D.seasonStandings.forEach(s => {
    if (!bySeason[s.season]) bySeason[s.season] = [];
    bySeason[s.season].push(s);
  });
  
  Object.keys(bySeason).sort((a,b) => b-a).forEach(season => {
    const standings = bySeason[season];
    const block = $("div", "season-block");
    block.append($("h3", null, season + " Season"));
    const table = $("table", "season-table");
    table.innerHTML = `
      <thead><tr>
        <th>#</th><th>Manager</th><th>Record</th><th>Points For</th>
      </tr></thead>
    `;
    const body = $("tbody");
    standings.forEach(s => {
      const row = $("tr" + (s.rank === 1 ? " champ" : ""));
      row.innerHTML = `
        <td class="rank${s.rank === 1 ? ' champ' : ''}">${s.rank}</td>
        <td class="name">${s.manager}</td>
        <td class="record">${s.wins}-${s.losses}</td>
        <td class="points">${pts(s.points_for)}</td>
      `;
      body.append(row);
    });
    table.append(body);
    block.append(table);
    sec.append(block);
  });
  app.append(sec);
}

/* ============================================================
   FALLBACK
============================================================ */
if (!D.champions && !D.championshipGames && !D.firstRoundByes && !D.playoffParticipants && 
    !D.allTimeRecords && !D.playoffRecords && !D.biggestPlayerGames && !D.bestPlayerSeasons &&
    !D.topTeamGames && !D.bottomTeamGames && !D.ironMan && !D.playerLoyalty && 
    !D.weeklyExtremes && !D.allTimeExtremes && !D.rivalryTrophies && !D.seasonStandings) {
  app.append($("p", "empty", "No League Lore data available yet."));
}
"""

PAGES = [("index.html", "Matchups"), ("scores.html", "Weekly Scores"), ("parlays.html", "Parlays"), ("halloffame.html", "League Lore")]


def nav(active):
    return "".join(
        f'<a href="{href}"' + (' aria-current="page"' if href == active else "") + f">{label}</a>"
        for href, label in PAGES
    )


def render(filename, title, desc, sub, script, data, updated):
    payload = json.dumps(data).replace("</", "<\\/")
    html = (
        TEMPLATE.replace("__SCRIPT__", script)
        .replace("__TITLE__", title)
        .replace("__DESC__", desc)
        .replace("__H1__", title)
        .replace("__SUB__", sub)
        .replace("__NAV__", nav(filename))
        .replace("__UPDATED__", updated)
        .replace("__DATA__", payload)
    )
    return html


def whole(n):
    return int(n) if n is not None else None


def main():
    database_url = os.environ["DATABASE_URL"]
    if database_url.startswith("postgres://"):
        database_url = "postgresql+psycopg2://" + database_url[len("postgres://"):]
    elif database_url.startswith("postgresql://"):
        database_url = "postgresql+psycopg2://" + database_url[len("postgresql://"):]
    engine = create_engine(database_url)
    with engine.connect() as conn:
        matchups = fetch_matchups(conn)
        parlays = fetch_parlays(conn)
        weekly_scores = fetch_weekly_scores(conn)
        champions = fetch_champions(conn)
        championship_games = fetch_championship_games(conn)
        first_round_byes = fetch_first_round_byes(conn)
        playoff_participants = fetch_playoff_participants(conn)
        all_time_records = fetch_all_time_records(conn)
        playoff_records = fetch_playoff_records(conn)
        biggest_player_games = fetch_biggest_player_games(conn)
        best_player_seasons = fetch_best_player_seasons(conn)
        top_team_games = fetch_top_team_games(conn)
        bottom_team_games = fetch_bottom_team_games(conn)
        iron_man = fetch_iron_man(conn)
        player_loyalty = fetch_player_loyalty(conn)
        weekly_extremes = fetch_weekly_extremes(conn)
        all_time_extremes = fetch_all_time_extremes(conn)
        rivalry_trophies = fetch_rivalry_trophies(conn)
        season_standings = fetch_season_standings(conn)

    season = whole(matchups[0]["season"]) if matchups else None
    week = whole(matchups[0]["week"]) if matchups else None
    score_week = whole(weekly_scores[0]["week"]) if weekly_scores else None
    score_season = whole(weekly_scores[0]["season"]) if weekly_scores else season
    updated = datetime.now(timezone.utc).strftime("%b %d, %Y")
    season_label = f"{season} season" if season else "This season"

    out = Path("site")
    out.mkdir(exist_ok=True)

    (out / "index.html").write_text(
        render(
            "index.html",
            f"{LEAGUE} - Week {week}" if week else f"{LEAGUE} - Matchups",
            "Fantasy football matchups with head-to-head history: all-time series, closest finish, and biggest blowout.",
            f"{season_label}: head-to-head history for every matchup",
            MATCHUPS_JS,
            {"matchups": matchups},
            updated,
        ),
        encoding="utf-8",
    )
    (out / "scores.html").write_text(
        render(
            "scores.html",
            f"{LEAGUE} - Week {score_week} Scores" if score_week else f"{LEAGUE} - Weekly Scores",
            "Every manager's score from the latest completed fantasy football week, with last place responsible for next week's parlay.",
            f"{score_season} season: Week {score_week} scores" if score_week else "Scores from the latest completed week",
            SCORES_JS,
            {"scores": weekly_scores},
            updated,
        ),
        encoding="utf-8",
    )
    (out / "parlays.html").write_text(
        render(
            "parlays.html",
            f"{LEAGUE} - Parlays",
            "Parlay hits and misses for each manager this fantasy football season.",
            f"{season_label}: hits and misses by manager",
            PARLAYS_JS,
            {"parlays": parlays},
            updated,
        ),
        encoding="utf-8",
    )
    (out / "halloffame.html").write_text(
        render(
            "halloffame.html",
            f"{LEAGUE} - League Lore",
            "League champions, playoff history, MVP awards, player loyalty, rivalry trophies, and all-time records.",
            "Champions, MVPs, Iron Men, Rivalries & All-Time Records",
            HALL_OF_FAME_JS,
            {
                "champions": champions,
                "championshipGames": championship_games,
                "firstRoundByes": first_round_byes,
                "playoffParticipants": playoff_participants,
                "allTimeRecords": all_time_records,
                "playoffRecords": playoff_records,
                "biggestPlayerGames": biggest_player_games,
                "bestPlayerSeasons": best_player_seasons,
                "topTeamGames": top_team_games,
                "bottomTeamGames": bottom_team_games,
                "ironMan": iron_man,
                "playerLoyalty": player_loyalty,
                "weeklyExtremes": weekly_extremes,
                "allTimeExtremes": all_time_extremes,
                "rivalryTrophies": rivalry_trophies,
                "seasonStandings": season_standings,
            },
            updated,
        ),
        encoding="utf-8",
    )
    print(f"Wrote site/index.html ({len(matchups)} matchups), site/scores.html ({len(weekly_scores)} scores), site/parlays.html ({len(parlays)} managers), and site/halloffame.html (League Lore)")


if __name__ == "__main__":
    main()