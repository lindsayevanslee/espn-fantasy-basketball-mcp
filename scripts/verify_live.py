#!/usr/bin/env python3
"""Verify the MCP server against your live ESPN league. Read-only.

Runs a handful of real requests through the same client the MCP tools use and prints a
PASS / FAIL / SKIP report. Nothing is written to ESPN. Cookie values are never printed.

Usage (from the repository root):

    uv run python scripts/verify_live.py

Credentials are taken from the environment (ESPN_LEAGUE_ID, ESPN_TEAM_ID, ESPN_S2, ESPN_SWID,
and optionally ESPN_YEAR, MY_TIMEZONE). Pass --year 2027 to check a specific season regardless
of ESPN_YEAR. Anything not set there is read from the `env` block of
this server's entry in your Claude Desktop config, so if Claude Desktop already works you need
no extra setup. Override the config location with --config PATH, or pick a specific server entry
with --server NAME.

Exit code: 0 if no check failed, 1 if any failed, 2 if configuration is missing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from espn_fantasy_basketball import _default_season  # noqa: E402
from espn_fantasy_basketball_mcp.backtest import collect_league_data, run_backtest  # noqa: E402
from espn_fantasy_basketball_mcp.client import ESPNFantasyBasketballClient  # noqa: E402


class _RequestCounter(logging.Filter):
    """Counts httpx request log lines and keeps them out of the report."""

    count = 0

    def filter(self, record: logging.LogRecord) -> bool:
        if "HTTP Request:" in record.getMessage():
            _RequestCounter.count += 1
            return False
        return True


ENV_KEYS = ("ESPN_LEAGUE_ID", "ESPN_TEAM_ID", "ESPN_S2", "ESPN_SWID", "ESPN_YEAR", "MY_TIMEZONE")


def default_claude_config_paths() -> list[Path]:
    """Where Claude Desktop keeps claude_desktop_config.json on each platform."""
    home = Path.home()
    return [
        home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
        Path(os.getenv("APPDATA", home / "AppData" / "Roaming"))
        / "Claude"
        / "claude_desktop_config.json",
        home / ".config" / "Claude" / "claude_desktop_config.json",
    ]


def pick_server(
    servers: dict[str, Any], preferred: str | None
) -> tuple[str, dict[str, str]] | None:
    """Choose the MCP server entry whose env block configures this project.

    Preference: an explicitly named server; otherwise the entry whose args mention this
    repository; otherwise the first entry with ESPN_LEAGUE_ID in its env.
    """
    if preferred:
        entry = servers.get(preferred)
        return (preferred, dict(entry.get("env", {}))) if isinstance(entry, dict) else None
    repo_dir = str(Path(__file__).resolve().parent.parent)
    with_league = [
        (name, dict(entry.get("env", {})))
        for name, entry in servers.items()
        if isinstance(entry, dict) and "ESPN_LEAGUE_ID" in entry.get("env", {})
    ]
    for name, env in with_league:
        args = " ".join(str(a) for a in servers[name].get("args", []))
        if repo_dir in args or "espn_fantasy_basketball" in args:
            return name, env
    return with_league[0] if with_league else None


def load_claude_desktop_env(config_path: str | None, server: str | None) -> str | None:
    """Fill missing ESPN_* / MY_TIMEZONE variables from the Claude Desktop config.

    Existing environment variables always win. Returns a description of what was used
    (file, server name, variable names), or None if nothing was loaded. Never logs values.
    """
    missing = [k for k in ENV_KEYS if not os.getenv(k)]
    if not missing:
        return None
    paths = [Path(config_path).expanduser()] if config_path else default_claude_config_paths()
    for path in paths:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            print(f"       could not read {path}: {exc}")
            continue
        chosen = pick_server(data.get("mcpServers", {}), server)
        if not chosen:
            continue
        name, env = chosen
        loaded = [k for k in missing if env.get(k)]
        for k in loaded:
            os.environ[k] = str(env[k])
        return f"{path} -> mcpServers['{name}'] supplied {loaded}"
    return None


# Teams whose abbreviations differ between ESPN endpoints. These are the ones the
# abbreviation bug affected; the rest of the league was already fine.
TRICKY_TEAMS = {9: "GSW", 26: "UTA", 27: "WAS", 3: "NOP", 18: "NYK", 24: "SAS"}


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def _add(self, status: str, name: str, detail: str = "") -> None:
        self.rows.append((status, name, detail))
        line = f"[{status}] {name}"
        if detail:
            line += f"\n       {detail}"
        print(line)

    def check(self, ok: bool, name: str, detail: str = "") -> bool:
        self._add("PASS" if ok else "FAIL", name, detail)
        return ok

    def skip(self, name: str, detail: str = "") -> None:
        self._add("SKIP", name, detail)

    def info(self, text: str) -> None:
        print(f"       {text}")

    def error(self, name: str, exc: BaseException) -> None:
        self._add("FAIL", name, f"{type(exc).__name__}: {exc}")

    @property
    def failed(self) -> int:
        return sum(1 for s, _, _ in self.rows if s == "FAIL")

    def summary(self) -> None:
        counts = {s: sum(1 for r in self.rows if r[0] == s) for s in ("PASS", "FAIL", "SKIP")}
        print("\n" + "=" * 72)
        print(f"PASS {counts['PASS']}   FAIL {counts['FAIL']}   SKIP {counts['SKIP']}")
        stats = ESPNFantasyBasketballClient.cache_stats()
        print(
            f"HTTP requests made: {_RequestCounter.count}   "
            f"cache hits: {stats['hits']}  misses: {stats['misses']}"
        )
        if counts["FAIL"]:
            print("Failed checks:")
            for s, name, detail in self.rows:
                if s == "FAIL":
                    print(f"  - {name}" + (f": {detail}" if detail else ""))


def section(title: str) -> None:
    print("\n" + "-" * 72)
    print(title)
    print("-" * 72)


def _scoreboard_abbrevs(raw: dict[str, Any]) -> list[str]:
    codes: set[str] = set()
    for event in raw.get("events", []):
        for comp in event.get("competitions", [{}])[0].get("competitors", []):
            codes.add(comp.get("team", {}).get("abbreviation", "?"))
    return sorted(codes)


async def next_game_dates(
    client: ESPNFantasyBasketballClient, teams: dict[int, str], days: int = 10
) -> dict[str, str]:
    """Find the next date (within `days`) each team plays, via the daily scoreboard."""
    found: dict[str, str] = {}
    wanted = set(teams.values())
    for offset in range(1, days + 1):
        day = (date.today() + timedelta(days=offset)).isoformat()
        games = await client.get_nba_schedule(day)
        for game in games:
            for competitor in game.competitions[0].competitors:
                code = client._normalize_nba_abbrev(competitor.team.abbreviation)
                if code in wanted and code not in found:
                    found[code] = day
        if wanted <= set(found):
            break
    return found


async def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--config", help="path to claude_desktop_config.json (default: platform location)"
    )
    parser.add_argument("--server", help="name of the mcpServers entry to read env from")
    parser.add_argument(
        "--year", type=int, help="ESPN season ID to use for this run, overriding ESPN_YEAR"
    )
    args = parser.parse_args()

    report = Report()
    logging.getLogger("httpx").addFilter(_RequestCounter())

    section("Configuration")
    source = load_claude_desktop_env(args.config, args.server)
    report.info(
        source or "all variables taken from the environment; Claude Desktop config not read"
    )

    league_id = os.getenv("ESPN_LEAGUE_ID")
    team_id_raw = os.getenv("ESPN_TEAM_ID")
    espn_s2 = os.getenv("ESPN_S2")
    swid = os.getenv("ESPN_SWID")
    if not league_id or not team_id_raw:
        print(__doc__)
        print(
            "ESPN_LEAGUE_ID and ESPN_TEAM_ID are required, in the environment or in your Claude Desktop config."
        )
        print("Looked for the config at:")
        for path in (
            [Path(args.config).expanduser()] if args.config else default_claude_config_paths()
        ):
            print(f"  {'found' if path.is_file() else 'missing'}: {path}")
        return 2
    team_id = int(team_id_raw)

    year_env = os.getenv("ESPN_YEAR")
    if args.year:
        year, year_source = args.year, "from --year"
    elif year_env:
        year, year_source = int(year_env), "from ESPN_YEAR"
    else:
        year, year_source = _default_season(), "computed default"

    report.info(
        f"league_id={league_id} team_id={team_id} timezone={os.getenv('MY_TIMEZONE', 'America/New_York (default)')}"
    )
    report.info(f"season={year} ({year_source})")
    report.info(
        f"cookies: espn_s2={'set' if espn_s2 else 'NOT SET'} swid={'set' if swid else 'NOT SET'}"
    )

    client = ESPNFantasyBasketballClient(int(league_id), year, espn_s2, swid)

    # ------------------------------------------------------------------ 1. season
    section("1. Season default -> league settings")
    settings = None
    try:
        settings = await client.get_league_settings()
        st = settings.status
        report.info(
            f"league='{settings.leagueName}' size={settings.size} seasonId={settings.seasonId} "
            f"scoring={settings.scoringSettings.scoringType}"
        )
        report.info(
            f"currentMatchupPeriod={st.currentMatchupPeriod} latestScoringPeriod={st.latestScoringPeriod} "
            f"isActive={st.isActive}"
        )
        report.check(
            settings.seasonId == year, "League settings come back for the requested season"
        )
        report.check(
            st.isActive,
            "Season is active",
            "" if st.isActive else "isActive=False usually means the season/year is wrong",
        )
        cats = [i.categoryName for i in settings.scoringSettings.scoringItems]
        report.info(f"scoring categories: {cats}")
        periods = settings.scheduleSettings.matchupPeriods
        cur_entry = periods.get(str(st.currentMatchupPeriod), [])
        anchor = await client._scoring_period_anchor(settings)
        if anchor:
            season_start = client._date_for_scoring_period(st.firstScoringPeriod or 1, *anchor)
            report.info(
                f"scoring period 1 (opening night) = {season_start}; today is period {anchor[0]}"
            )
        window = await client.get_matchup_period_dates(st.currentMatchupPeriod, settings)
        report.info(
            f"matchup period {st.currentMatchupPeriod} covers {max(1, len(cur_entry))} week(s) "
            f"(mapping entry {cur_entry}) -> {window[0] if window else '?'}..{window[1] if window else '?'}"
        )
        multi = {k: v for k, v in periods.items() if len(v) > 1}
        dates = settings.scheduleSettings.matchupPeriodDates or {}
        nxt = str(st.currentMatchupPeriod + 1)
        report.info(
            f"matchupPeriodDates: current={dates.get(str(st.currentMatchupPeriod))} next={dates.get(nxt)}"
        )
        report.check(
            bool(dates),
            "Settings expose calendar dates for matchup periods",
            f"{len(dates)} periods",
        )
        report.info(f"position limits: {settings.rosterSettings.positionLimitNames}")
        report.info(
            f"waivers: {settings.acquisitionSettings.waiverProcessDays} at hour "
            f"{settings.acquisitionSettings.waiverProcessHour} ET = "
            f"{settings.acquisitionSettings.waiverProcessTimeLocal}"
        )
        slot_names = settings.rosterSettings.lineupSlotNames or {}
        used_slots = {
            f"{k}={slot_names.get(k, '?')}": v
            for k, v in settings.rosterSettings.lineupSlotCounts.items()
            if v
        }
        report.info(f"lineup slot counts (id=name: count): {used_slots}")
        report.info(
            "  compare the slot names above with the ESPN lineup page; UTIL should be id 11"
        )
        report.check(
            bool(periods),
            "League settings include the matchupPeriods mapping",
            f"{len(periods)} periods; multi-week: {multi or 'none'}",
        )
        if window:
            today_et = datetime.now(ZoneInfo("America/New_York")).date()
            report.check(
                window[0] <= today_et <= window[1],
                "Mapped dates for the current matchup period contain today",
                f"{window[0]}..{window[1]} vs today(ET)={today_et}",
            )
    except Exception as exc:  # noqa: BLE001
        report.error("Fetch league settings", exc)
        traceback.print_exc()
        report.summary()
        return 1

    # ------------------------------------------------------------------ 2. scoreboard
    section("2. Today's NBA scoreboard -> canonical abbreviations")
    games: dict[str, Any] = {}
    team_map: dict[int, str] = {}
    try:
        raw = await client._make_request(f"{client.NBA_BASE_URL}/scoreboard")
        raw_codes = _scoreboard_abbrevs(raw)
        games, team_map = client._parse_todays_games(raw)
        static = client._get_pro_team_id_to_abbrev()
        report.info(f"{len(raw.get('events', []))} games today")
        report.info(f"raw ESPN codes:        {raw_codes}")
        report.info(f"canonical cache keys:  {sorted(games)}")
        report.check(
            len(games) == 2 * len(raw.get("events", [])),
            "Every game produced two cache entries (home and away)",
        )
        unmapped = sorted(k for k in games if k not in static.values())
        report.check(
            not unmapped,
            "Every team on today's scoreboard maps to a code in the static proTeamId map",
            f"unmapped: {unmapped}" if unmapped else "",
        )
        playing = {pid: code for pid, code in TRICKY_TEAMS.items() if code in games}
        if playing:
            for pid, code in playing.items():
                with_map = client._resolve_pro_team_abbrev(pid, None, team_map)
                static_only = client._resolve_pro_team_abbrev(pid)
                report.check(
                    with_map in games and static_only in games,
                    f"Formerly-broken team {code} (proTeamId {pid}) resolves to a cache key",
                    f"with today's map -> {with_map}, static -> {static_only}, game: {games.get(code)}",
                )
        else:
            upcoming = await next_game_dates(client, TRICKY_TEAMS)
            when = (
                ", ".join(f"{c} on {d}" for c, d in sorted(upcoming.items()))
                or "none found in 10 days"
            )
            report.skip(
                "None of GSW/UTA/WAS/NOP/NYK/SAS play today; re-run on a day one does",
                f"next games: {when}",
            )
    except Exception as exc:  # noqa: BLE001
        report.error("Fetch and parse today's scoreboard", exc)
        traceback.print_exc()

    # ------------------------------------------------------------------ 3. roster
    section("3. Your roster -> todaysGame consistency")
    try:
        roster = await client.get_team_roster(team_id)
        static_codes = set(client._get_pro_team_id_to_abbrev().values())
        mismatches: list[str] = []
        bad_codes: list[str] = []
        print(f"       {'player':<26}{'team':<6}{'slot (id)':<12}{'injury':<12}today")
        for entry in roster.entries:
            p = entry.playerPoolEntry.player
            code = p.proTeamAbbrev
            expected = code in games if code else False
            actual = entry.todaysGame is not None
            if expected != actual:
                mismatches.append(
                    f"{p.fullName} ({code}): scoreboard={expected} todaysGame={actual}"
                )
            if p.proTeamId and code not in static_codes:
                bad_codes.append(f"{p.fullName}: proTeamId={p.proTeamId} abbrev={code}")
            tg = entry.todaysGame
            today_txt = f"{'vs' if tg.home else '@'} {tg.opponent} {tg.time}" if tg else "-"
            slot_txt = f"{entry.lineupSlotName or ''} ({entry.lineupSlotId})"
            print(
                f"       {p.fullName[:25]:<26}{(code or '?'):<6}{slot_txt:<12}"
                f"{(entry.injuryStatus or ''):<12}{today_txt}"
            )
        report.check(
            not mismatches,
            "Every roster player has todaysGame exactly when their team is on the scoreboard",
            "; ".join(mismatches),
        )
        report.check(
            not bad_codes,
            "Every roster player's team code is canonical",
            "; ".join(bad_codes),
        )
    except Exception as exc:  # noqa: BLE001
        report.error("Fetch roster", exc)
        traceback.print_exc()

    # ------------------------------------------------------------------ 4. analyze_matchup
    section("4. analyze_matchup (current week) -> games remaining and projections")
    try:
        current = settings.status.currentMatchupPeriod
        report.info("this makes many requests; allow 30-90 seconds")
        analysis = await client.analyze_matchup(team_id, current)
        # The end-of-day score leaves out today's games; the live one is what ESPN shows
        report.check(
            analysis.scoreSource == "live",
            "current matchup is read from ESPN's live score (cumulativeScoreLive)",
            analysis.scoreNote or f"scoreSource={analysis.scoreSource}",
        )
        window = await client.get_matchup_period_dates(current, settings)
        start, end = (window[0].isoformat(), window[1].isoformat()) if window else (None, None)
        schedule = await client.get_roster_schedule_summary(team_id, start, end, current)
        week_games = {ps.playerId: ps.gamesThisWeek for ps in schedule.playerSchedules}

        report.info(
            f"{analysis.yourTeamName} vs {analysis.opponentTeamName}, matchup period {current}, "
            f"week {start}..{end}"
        )
        report.info(
            f"games remaining: you={analysis.yourGamesRemaining} "
            f"(of {schedule.totalGamesThisWeek} this week) opp={analysis.opponentGamesRemaining}; "
            f"expected after availability: you={analysis.yourExpectedGames} "
            f"opp={analysis.opponentExpectedGames}"
        )
        report.check(
            (analysis.yourGamesRemaining or 0) <= schedule.totalGamesThisWeek,
            "Team games remaining <= games this week",
        )
        over = [
            f"{r.playerName}: remaining={r.gamesRemaining} week={week_games.get(r.playerId)}"
            for r in analysis.playerRecommendations
            if r.gamesRemaining is not None
            and week_games.get(r.playerId) is not None
            and r.gamesRemaining > week_games[r.playerId]
        ]
        report.check(
            not over, "Each player's games remaining <= their games this week", "; ".join(over)
        )

        print(
            f"\n       {'category':<22}{'you':>10}{'opp':>10}{'you proj':>10}{'opp proj':>10}  result"
        )
        regress: list[str] = []
        for c in analysis.categoryProjections:
            pct = c.category in ("fieldGoalPercentage", "freeThrowPercentage")
            fmt = (lambda v: f"{v:.3f}") if pct else (lambda v: f"{v:.0f}")
            yp = fmt(c.yourProjected) if c.yourProjected is not None else "-"
            op = fmt(c.opponentProjected) if c.opponentProjected is not None else "-"
            print(
                f"       {c.category:<22}{fmt(c.yourCurrent):>10}{fmt(c.opponentCurrent):>10}"
                f"{yp:>10}{op:>10}  {c.projectedResult}{' (close)' if c.isClose else ''}"
            )
            if not pct and c.yourProjected is not None and c.yourProjected < c.yourCurrent - 1e-6:
                regress.append(c.category)
        report.check(
            not regress,
            "Counting-category projections never fall below the current score",
            f"regressed: {regress}",
        )

        # Range of outcomes: sane probabilities, and game logs actually reached the model
        odds = analysis.outcomeRange

        # Ranges are rounded (4 places for percentages, 1 for counts) and the projection is
        # not, so allow half a rounding step: with no games left the range is a single point
        def step(c: Any) -> float:
            return 5e-5 if c.category in ("fieldGoalPercentage", "freeThrowPercentage") else 0.05

        bad_ranges = [
            c.category
            for c in analysis.categoryProjections
            if c.yourRange is None
            or c.yourProjected is None
            or not (c.yourRange[0] - step(c) <= c.yourProjected <= c.yourRange[1] + step(c))
            or c.winProbability is None
            or not 0.0 <= c.winProbability <= 1.0
        ]
        report.check(
            odds is not None and not bad_ranges,
            "Every category has a range around its projection and a win probability",
            f"missing or inconsistent: {bad_ranges}",
        )
        if odds is not None:
            total = (
                odds.matchupWinProbability
                + odds.matchupTieProbability
                + odds.matchupLossProbability
            )
            report.check(
                abs(total - 1.0) < 0.01,
                "Matchup win / tie / loss probabilities sum to 1",
                f"sum {total:.3f}",
            )
            report.check(
                not (odds.varianceSource or "").startswith("0 of"),
                "Game logs reached the range (some players use their own spread)",
                odds.varianceSource or "",
            )
            report.info(
                f"matchup win probability {odds.matchupWinProbability:.0%}, expected categories "
                f"{odds.expectedCategoryWins:g}-{odds.expectedCategoryLosses:g}-"
                f"{odds.expectedCategoryTies:g}; {odds.varianceSource}"
            )

        print(f"\n       {'player':<26}{'left':>5}{'/wk':>4}  {'status':<12}helped / hurt")
        for r in analysis.playerRecommendations[:15]:
            print(
                f"       {r.playerName[:25]:<26}{r.gamesRemaining or 0:>5}"
                f"{week_games.get(r.playerId, 0):>4}  {(r.availability or ''):<12}"
                f"{', '.join(r.categoriesHelped) or '-'} / {', '.join(r.categoriesHurt) or '-'}"
            )
        for warning in analysis.lineupWarnings:
            report.info(f"lineup warning: {warning}")
        for note in analysis.strategyNotes:
            report.info(f"note: {note}")
    except Exception as exc:  # noqa: BLE001
        report.error("analyze_matchup", exc)
        traceback.print_exc()

    # ------------------------------------------------------------------ 4b. review, moves
    section("4b. review_matchup (last finished week) and the transaction window")
    try:
        from espn_fantasy_basketball_mcp.review import review_matchup

        finished = settings.status.currentMatchupPeriod - 1
        if finished < 1:
            report.skip("review_matchup", "no finished matchup period yet")
        else:
            review = await review_matchup(client, team_id, finished)
            report.info(
                f"matchup period {finished}: actual {review.actualRecord}, expected "
                f"{review.expectedRecord} on {review.basis}"
            )
            # A finished week's box scores must add up to ESPN's own matchup score
            for label, side in (("your", review.yourTeam), ("opponent's", review.opponentTeam)):
                report.check(
                    not side.unreconciled,
                    f"{label} box scores add up to ESPN's score for a finished week",
                    f"score - box scores: {side.unreconciled}",
                )
        periods = await client.transaction_periods()
        moves = await client.get_transactions(limit=200)
        report.check(
            len(periods) > 1,
            "transaction log searches a window of days",
            f"scoring periods {periods[0]}-{periods[-1]}: {len(moves)} moves" if periods else "",
        )
    except Exception as exc:  # noqa: BLE001
        report.error("review_matchup / transactions", exc)
        traceback.print_exc()

    # ------------------------------------------------------------------ 5. search
    section("5. search_players -> find a player from your own roster by surname")
    try:
        roster = await client.get_team_roster(team_id)
        target = next(
            (e.playerPoolEntry.player for e in roster.entries if e.playerPoolEntry.player.lastName),
            None,
        )
        if target is None:
            report.skip("No roster player with a last name to search for")
        else:
            query = target.lastName or ""
            results = await client.search_players(query, limit=5)
            report.info(
                f"query='{query}' -> "
                + ", ".join(
                    f"{r.fullName} ({r.proTeamAbbrev}, score {r.matchScore}, "
                    f"{'FA' if r.isFreeAgent else (r.fantasyTeamName or 'owned')})"
                    for r in results
                )
            )
            hit = next((r for r in results if r.playerId == target.id), None)
            report.check(hit is not None, f"Search for '{query}' finds {target.fullName}")
            if hit is not None:
                report.check(
                    hit.fantasyTeamId == team_id and hit.isFreeAgent is False,
                    "Search reports the player as owned by your team",
                    f"fantasyTeamId={hit.fantasyTeamId} isFreeAgent={hit.isFreeAgent}",
                )
            pool = await client.get_pro_players()
            report.check(len(pool) > 300, "Active player list is populated", f"{len(pool)} players")
    except Exception as exc:  # noqa: BLE001
        report.error("search_players", exc)
        traceback.print_exc()

    # ------------------------------------------------------------------ 6. invariants
    section("6. Data invariants -> records, rosters, injury statuses, response notes")
    try:
        teams = await client.get_league_teams(my_team_id=team_id)
        st = settings.status
        completed = max(0, st.currentMatchupPeriod - 1)
        n_cats = len(settings.scoringSettings.scoringItems)
        mine = next((t for t in teams if t.id == team_id), None)
        report.check(mine is not None and mine.isMyTeam is True, "get_league_teams marks your team")
        for t in teams:
            o = t.record.overall if t.record else None
            m = t.matchupRecord
            espn_txt = f"{o.wins}-{o.losses}-{o.ties or 0}" if o else "?"
            matchup_txt = f"{m.wins}-{m.losses}-{m.ties}" if m else "?"
            print(
                f"       {t.standingsRank:>2}. {t.abbrev:<6}{t.name[:24]:<26}"
                f"ESPN {espn_txt:<9} matchups {matchup_txt:<7} seed {t.playoffSeed or '?'}"
            )
        seeds = [t.playoffSeed for t in teams]
        report.info(
            "standings order from ESPN playoffSeed"
            if seeds and len(set(seeds)) == len(teams)
            else "standings order from ESPN record (playoffSeed not distinct); ties keep ESPN's order"
        )
        if settings.scoringSettings.scoringType == "H2H_CATEGORY":
            total = sum(
                t.record.overall.wins + t.record.overall.losses + (t.record.overall.ties or 0)
                for t in teams
                if t.record and t.record.overall
            )
            report.check(
                total == n_cats * len(teams) * completed,
                "ESPN record sums to categories x teams x completed periods (category record)",
                f"{total} vs {n_cats} x {len(teams)} x {completed}",
            )
        over = [
            f"{t.abbrev}: {t.matchupRecord.wins + t.matchupRecord.losses + t.matchupRecord.ties}"
            for t in teams
            if t.matchupRecord
            and t.matchupRecord.wins + t.matchupRecord.losses + t.matchupRecord.ties > completed
        ]
        report.check(
            not over,
            "Every matchup record covers at most the completed matchup periods",
            "; ".join(over) or f"{completed} completed",
        )
        stats = await client.get_team_season_stats(team_id)
        report.info(
            f"season stats: matchups {stats.matchupWins}-{stats.matchupLosses}-{stats.matchupTies} "
            f"over {stats.completedMatchupPeriods} completed; ESPN {stats.espnRecord} "
            f"({stats.espnRecordType}); gamesBack={stats.gamesBack}"
        )
        report.check(
            (stats.matchupWins or 0) + (stats.matchupLosses or 0) + (stats.matchupTies or 0)
            <= completed,
            "get_team_season_stats matchup record is bounded by completed periods",
        )
        foreign: list[str] = []
        conflicts: list[str] = []
        no_timetable: list[str] = []
        return_types: dict[str, int] = {}
        notes: list[str] = []
        for t in teams:
            r = await client.get_team_roster(t.id)
            if r.note:
                notes.append(r.note)
            for e in r.entries:
                p = e.playerPoolEntry.player
                if e.playerPoolEntry.onTeamId not in (None, t.id):
                    foreign.append(
                        f"{t.abbrev}: {p.fullName} onTeamId={e.playerPoolEntry.onTeamId}"
                    )
                details = (p.injuryDetails or "").lower()
                if (
                    (p.injuryStatus or "").upper() == "OUT"
                    and ("probable" in details or "questionable" in details)
                    and not p.injuryStatusNote
                ):
                    conflicts.append(f"{p.fullName}: OUT but {p.injuryDetails!r}")
                if p.injuryReturnDate:
                    kind = p.injuryReturnDateType or "none"
                    return_types[kind] = return_types.get(kind, 0) + 1
                    if ("timetable" in details or "indefinitely" in details) and kind == "reported":
                        no_timetable.append(f"{p.fullName}: {p.injuryDetails!r}")
        report.check(not foreign, "No roster entry belongs to another team", "; ".join(foreign))
        report.check(
            not conflicts,
            "Every OUT status contradicted by the injury report carries injuryStatusNote",
            "; ".join(conflicts),
        )
        # A note saying there is no timetable must not make the listed date a real return
        report.check(
            not no_timetable,
            "No return date is called 'reported' beside a note with no timetable",
            "; ".join(no_timetable) or f"return date types on rosters: {return_types}",
        )
        import re as _re

        from espn_fantasy_basketball import mcp as _mcp

        schemas = {tool.name: tool.inputSchema for tool in await _mcp.list_tools()}
        bad_hints = []
        for note in notes:
            for tool_name, param in _re.findall(r"call (\w+) with (\w+)=", note):
                if param not in schemas.get(tool_name, {}).get("properties", {}):
                    bad_hints.append(f"{tool_name}.{param}")
        report.check(
            not bad_hints,
            "Every parameter named in a response note exists on the tool it names",
            "; ".join(bad_hints) or f"{len(notes)} note(s) checked",
        )
        leaking = [
            name
            for name, schema in schemas.items()
            if {"espn_s2", "swid"} & set(schema.get("properties", {}))
        ]
        report.check(not leaking, "No tool schema accepts the ESPN cookies", "; ".join(leaking))
    except Exception as exc:  # noqa: BLE001
        report.error("Data invariants", exc)
        traceback.print_exc()

    # ------------------------------------------------------------------ lineup and streamers
    section("optimize_lineup exclusions and rank_streamers pool status")
    try:
        period = settings.status.currentMatchupPeriod + 1
        report.info("this makes many requests; allow 30-90 seconds")
        ranking = await client.rank_streamers(team_id, matchup_period=period, pool_size=10, top=10)
        unlabelled = [o.playerName for o in ranking.options if o.availabilityStatus is None]
        report.check(
            bool(ranking.options) and not unlabelled,
            "Every streamer option says FREEAGENT or WAIVERS",
            "; ".join(unlabelled)
            or ", ".join(f"{o.playerName}={o.availabilityStatus}" for o in ranking.options),
        )
        lineup = await client.optimize_lineup(team_id, period, top=1)
        starters = set(lineup.options[0].lineup.values()) if lineup.options else set()
        roster = await client.get_team_roster(team_id)
        target = next(
            (e for e in roster.entries if e.playerPoolEntry.player.fullName in starters), None
        )
        if target is None or len(lineup.lineupLockRule or "") == 0:
            report.skip("optimize_lineup exclusion", "no starter to exclude")
        else:
            name = target.playerPoolEntry.player.fullName
            without = await client.optimize_lineup(
                team_id, period, top=3, exclude_ids=[target.playerId]
            )
            started = [o.rank for o in without.options if name in o.lineup.values()]
            daily = any(n.startswith("exclude_ids has no effect") for n in without.notes)
            report.check(
                daily or not started,
                f"optimize_lineup never starts an excluded player ({name})",
                "daily-lock league: exclusion does not apply"
                if daily
                else f"started in option(s) {started}"
                if started
                else f"best without him: {without.options[0].projectedRecord}",
            )
    except Exception as exc:  # noqa: BLE001
        report.error("Lineup and streamers", exc)
        traceback.print_exc()

    # ------------------------------------------------------------------ backtest inputs
    section("backtest: stored lineups and season game logs")
    try:
        finished = settings.status.currentMatchupPeriod - 1
        if finished < 1:
            report.skip("backtest inputs", "no finished matchup period yet")
        else:
            data = await collect_league_data(client, [finished])
            teams = data.lineups.get(finished, {})
            report.check(
                bool(teams) and all(teams.values()),
                f"Stored lineups read for matchup period {finished}",
                f"{len(teams)} teams, {sum(len(t) for t in teams.values())} started players, "
                f"{len(data.matchups.get(finished, []))} matchups",
            )
            sat_out = sum(1 for g in data.games.values() for box in g.values() if box is None)
            report.check(
                bool(data.games) and all(data.games.values()),
                "Every started player has a season game log",
                f"{len(data.games)} players, {sat_out} team games sat out, "
                f"{len(data.priors)} with last season's averages",
            )
            result = run_backtest(data, bases=["season"], universes=["league"])
            text = result.reconciliation or "ESPN sent no matchup scores to compare with"
            report.check(
                result.reconciliation is not None and "Largest gaps" not in text,
                "Box scores on started days add up to ESPN's matchup scores",
                text,
            )
    except Exception as exc:  # noqa: BLE001
        report.error("Backtest inputs", exc)
        traceback.print_exc()

    report.summary()
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
