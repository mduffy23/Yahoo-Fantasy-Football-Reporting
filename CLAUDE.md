# Mercy Fantasy - Project Notes

## Data Model & Common Issues

### Matchup History Duplication
The `matchuphistory` table stores **one row per participant** in a matchup (i.e., both winner and loser each get a row for the same game). When querying for head-to-head history, this causes duplicate games to appear.

**Fix applied in `fetch_matchups()`**: Deduplicate by `(season, week, frozenset({winningmanager, losingmanager}))` so the same game isn't shown twice regardless of which team's perspective is stored.

### Playoff Records - SAME ISSUE LIKELY EXISTS
The `playoffs_matchups` table likely has the same structure - one row per participant per playoff game. The `PLAYOFF_RECORDS_SQL` query uses CTEs that count wins/losses from this table, which would double-count if not properly deduplicated.

**To fix**: The playoff wins/losses CTEs should deduplicate by `(season, week, matchup_id, frozenset({manager1, manager2}))` before counting, or join on a unique matchup identifier.

## Page Structure

### halloffame.html (League Lore) Sections (current order):
1. League Champions
2. Championship Games
3. Regular Season Champions (1st Round Byes)
4. Playoff Appearances by Season
5. All-Time Records (Regular Season)
6. Playoff Records
7. MVP Awards
8. Iron Man Award
9. Player Loyalty
10. Weekly Blowouts & Nail-Biters  ← **MOVE TO LAST**
11. All-Time Extremes
12. Rivalry Trophies
13. Season-by-Season Standings

### Requested Changes:
- Move "Weekly Blowouts & Nail-Biters" to be the **last section**
- Make it a **collapsible dropdown** (`<details>`), **collapsed by default**

## Theme Toggle
- Default (no `data-theme`): Shows moon icon 🌙 (dark mode default)
- `data-theme="light"`: Shows sun icon ☀️
- `data-theme="dark"`: Should show moon icon 🌙 (but buggy CSS had it showing sun)
- Fixed by removing the explicit `html[data-theme="dark"] .theme-toggle` rules

## Build Process
Run `python build_weekly_report.py` with `DATABASE_URL` set to regenerate all 4 pages in `site/`.