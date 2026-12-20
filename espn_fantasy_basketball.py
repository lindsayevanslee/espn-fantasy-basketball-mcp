#!/usr/bin/env python3
"""ESPN Fantasy Basketball MCP Server using FastMCP."""

import difflib
import logging
import os
import re
from collections.abc import Sequence
from datetime import date
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ContentBlock
from pydantic import BaseModel

from espn_fantasy_basketball_mcp.backtest import REFERENCE_BASIS, collect_league_data, run_backtest
from espn_fantasy_basketball_mcp.client import ESPNFantasyBasketballClient
from espn_fantasy_basketball_mcp.review import review_matchup as review_matchup_impl

# Configure logging to stderr
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("espn-fantasy-basketball-mcp")


# Words a caller might use for an argument, mapped to the argument they mean. Checked before
# string similarity, which cannot tell that "bench" means sit_ids.
_ARGUMENT_SYNONYMS: dict[str, str] = {
    "bench": "sit_ids",
    "benched": "sit_ids",
    "sit": "sit_ids",
    "sat": "sit_ids",
    "start": "start_ids",
    "starter": "start_ids",
    "starters": "start_ids",
    "drop": "drop_ids",
    "drops": "drop_ids",
    "remove": "drop_ids",
    "cut": "drop_ids",
    "add": "add_ids",
    "adds": "add_ids",
    "pickup": "add_ids",
    "absent": "absent_ids",
    "out": "absent_ids",
    "injured": "absent_ids",
    "miss": "missed_games",
    "missed": "missed_games",
    "misses": "missed_games",
    "week": "matchup_period",
    "period": "matchup_period",
    "team": "team_id",
    "league": "league_id",
    "season": "year",
}


def _suggest(arg: str, accepted: list[str]) -> str:
    """ " (did you mean 'sit_ids' or 'absent_ids'?)" for an unknown argument, or ""."""
    words = [w.lower() for w in re.split(r"[_\W]+|(?<=[a-z])(?=[A-Z])", arg) if w]
    by_meaning = [_ARGUMENT_SYNONYMS[w] for w in words if _ARGUMENT_SYNONYMS.get(w) in accepted]
    by_spelling = difflib.get_close_matches(arg, accepted, n=2, cutoff=0.6)
    seen: list[str] = []
    for name in by_meaning + by_spelling:
        if name not in seen:
            seen.append(name)
    if not seen:
        return ""
    return " (did you mean " + " or ".join(f"'{n}'" for n in seen[:2]) + "?)"


class StrictFastMCP(FastMCP):
    """FastMCP that rejects arguments a tool does not declare.

    The SDK validates arguments with a pydantic model that ignores unknown fields, so a call
    with a misspelt parameter (bench_ids for sit_ids) ran as if the parameter had been left
    out and returned a normal-looking answer. An unknown name is now an error that names the
    accepted arguments and the closest match.
    """

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        tool = self._tool_manager.get_tool(name)
        if tool is not None:
            accepted = sorted((tool.parameters or {}).get("properties", {}))
            unknown = sorted(set(arguments) - set(accepted))
            if unknown:
                hints = [f"'{arg}'" + _suggest(arg, accepted) for arg in unknown]
                raise ValueError(
                    f"Unknown argument(s) for {name}: {', '.join(hints)}. Accepted arguments: "
                    f"{', '.join(accepted)}"
                )
        return await super().call_tool(name, arguments)


# Create the FastMCP server
mcp = StrictFastMCP("ESPN Fantasy Basketball")

# Fields that duplicate named ones and are left out of every tool's output: the raw stat-ID
# block on a matchup side (categoryScores, componentStats and categoryWins/Losses/Ties carry
# the same data by name).
_MATCHUP_SIDE_EXCLUDE = {"cumulativeScore": True}
_MATCHUP_EXCLUDE = {"home": _MATCHUP_SIDE_EXCLUDE, "away": _MATCHUP_SIDE_EXCLUDE}
_CURRENT_MATCHUP_EXCLUDE = {
    "yourTeam": _MATCHUP_SIDE_EXCLUDE,
    "opponentTeam": _MATCHUP_SIDE_EXCLUDE,
}


def _dump(model: BaseModel, exclude: dict[str, Any] | None = None) -> dict[str, Any]:
    """Serialise a model for the MCP response without null fields.

    Every optional field that ESPN did not populate (jersey, ownership on a roster view, ...)
    would otherwise be sent as null on every player, which roughly doubled response sizes.
    A field that is absent means "not available", exactly as null did.
    """
    return model.model_dump(exclude_none=True, exclude=exclude)


def _listing(key: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Wrap a list result in one object: {"count": n, key: [...]}.

    FastMCP turns a tool that returns a Python list into one content block per element, so
    Claude saw N separate JSON objects instead of one list. Every tool that returns several
    items goes through here, so every tool response is a single JSON object.
    """
    return {"count": len(items), key: items}


def _default_season(today: date | None = None) -> int:
    """Return the ESPN season ID for the NBA season in progress (or next up).

    ESPN labels a season by the calendar year it *ends* in: the 2026-27 season is 2027.
    The regular season tips off in October, so October through December map to the
    following year and January through September map to the current year.

    During September draft prep for a new season, set ESPN_YEAR explicitly.

    Args:
        today: Date to evaluate (defaults to today; injectable for tests)
    """
    today = today or date.today()
    return today.year + 1 if today.month >= 10 else today.year


def _get_espn_credentials(
    league_id: int | None = None,
    year: int | None = None,
) -> tuple[int, int, str | None, str | None]:
    """Resolve league, season and ESPN cookies for a tool call.

    The league ID and season may be passed as tool parameters, with ESPN_LEAGUE_ID and
    ESPN_YEAR as fallbacks. The cookies are read from ESPN_S2 and ESPN_SWID only: they grant
    full access to the owner's ESPN account, and accepting them as tool parameters would put
    them into the conversation transcript, so no tool exposes them in its schema.

    Args:
        league_id: League ID parameter (optional)
        year: Year parameter (optional)

    Returns:
        Tuple of (league_id, year, espn_s2, swid)
    """
    final_league_id = league_id or int(os.getenv("ESPN_LEAGUE_ID", "0"))
    final_year = year or int(os.getenv("ESPN_YEAR") or _default_season())
    espn_s2 = os.getenv("ESPN_S2") or None
    swid = os.getenv("ESPN_SWID") or None
    return final_league_id, final_year, espn_s2, swid


def _get_team_id(team_id: int | None = None) -> int | None:
    """Get team ID from parameter or environment variable.

    Args:
        team_id: Team ID parameter (optional)

    Returns:
        Team ID with environment fallback, or None if not configured
    """
    if team_id is not None:
        return team_id

    env_team_id = os.getenv("ESPN_TEAM_ID")
    return int(env_team_id) if env_team_id else None


@mcp.tool()
async def get_league_teams(
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Get all teams in an ESPN Fantasy Basketball league.

    Args:
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        One object: {"count": N, "teams": [...]}, never a bare list.
        List of team dictionaries in standings order (standingsRank 1 = first; ESPN's own
        playoffSeed is alongside). isMyTeam is true for the team ESPN_TEAM_ID points at.
        `record` is ESPN's record: recordType / recordDescription say whether it counts
        categories (H2H Each Category, where ESPN's standings are category totals) or
        matchups. matchupRecord is the matchup-level W-L-T derived from decided schedule
        results, with completedMatchupPeriods saying how many it covers. waiverRank is the
        team's place in the waiver order (1 = first claim), and acquisitionsThisMatchup /
        acquisitionLimitThisMatchup / acquisitionsRemainingThisMatchup show adds used against
        the effective per-matchup limit; matchupAcquisitionTotalsNote explains an entry for a
        period that has not started.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    teams = await client.get_league_teams(my_team_id=_get_team_id())
    return _listing("teams", [_dump(team) for team in teams])


@mcp.tool()
async def get_league_settings(
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Get league settings including schedule, roster, scoring, and acquisition configuration.

    This provides important information for making recommendations:
    - Week boundaries and matchup periods
    - Lineup lock times and position limits
    - Waiver processing schedule and acquisition limits
    - Trade deadline and veto rules
    - Scoring categories and settings

    Args:
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with league settings including:
        - scheduleSettings: Week boundaries, matchup periods, playoff settings
        - rosterSettings: Lineup slots, position limits, lock times
        - acquisitionSettings: Waiver schedule, acquisition limits, acquisitionLimitDescription
          ("1 per day, so 7 for matchup period 2 (7 days)"), effectiveLimitByMatchupPeriod (a
          per-day limit times the days in each period), waiverOrderReset / waiverOrderDescription
        - tradeSettings: Trade deadline, veto rules
        - scoringSettings: Scoring categories and type
        - status: currentMatchupPeriod (a week) with currentMatchupPeriodDates, and
          latestScoringPeriod (a day counter; 1 = opening night) with latestScoringPeriodDate

        scheduleSettings.matchupPeriodDates is the authoritative period -> [first_day, last_day]
        mapping; the raw matchupPeriods is week-indexed and should not be read as days.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    settings = await client.get_league_settings()
    return _dump(settings)


@mcp.tool()
async def get_team_roster(
    team_id: int | None = None,
    league_id: int | None = None,
    year: int | None = None,
    scoring_period: int | None = None,
) -> dict:
    """Get roster for a specific team in an ESPN Fantasy Basketball league.

    Args:
        team_id: Team ID to get roster for (optional, uses ESPN_TEAM_ID env var)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)
        scoring_period: Specific scoring period, i.e. a day index where 1 is opening night
            (optional; omit for today's roster). The response says which period and date it
            is for (scoringPeriodId / scoringPeriodDate, plus requestedScoringPeriod and the
            espnScoringPeriodId ESPN echoed), whether that lineup is locked, and the league's
            lineupLockRule: with INDIVIDUAL_GAME use scoringPeriodId + 1 for tomorrow's editable
            lineup; with FIRSTGAME_WEEKLY the lineup stays locked until the next matchup period
            and the note says when that starts. When omitted, players ESPN
            still lists but who were dropped (onTeamId no longer this team) are removed and
            named in staleEntriesRemoved; a historical day is returned exactly as stored.
            Exception: under a weekly lock a dropped player still locked into a STARTING slot
            keeps scoring for this team until the matchup period ends, so he stays on the
            roster with droppedStillInLineup=true (also listed in droppedStillInLineup).

    Returns:
        Dictionary with team roster including all players, positions, per-game stats
        (gamesPlayed is null when ESPN does not report it; fg_pct/ft_pct are null exactly when
        fga/fta is 0), injury status plus injuryDetails / injuryReturnDate when ESPN
        publishes a reason, today's game, and per-slot lock state for that scoring period
        (each entry's lineupLocked, plus lockedSlots / unlockedSlots lists)
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    roster = await client.get_team_roster(team_id, scoring_period)
    return _dump(roster)


@mcp.tool()
async def get_team_season_stats(
    team_id: int | None = None,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Get team statistics aggregated across the entire season.

    This aggregates stats from all matchups in the season for a specific team.

    Args:
        team_id: Team ID to get season stats for (optional, uses ESPN_TEAM_ID env var)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with team season statistics including:
        - categoryScores: Season totals for each scoring category
        - componentStats: Component stats totals (FGM, FGA, FTM, FTA, etc.)
        - matchupWins / matchupLosses / matchupTies: one result per completed matchup period,
          from the schedule's decided results (never category tallies);
          completedMatchupPeriods says how many periods they cover
        - espnRecord with espnRecordType / espnRecordDescription: ESPN's own record, which in
          an H2H Each Category league counts categories and is what the standings use
        - winPercentage: Win percentage (wins / (wins + losses), excludes ties)
        - gamesBack: Games behind the leader on the matchup record (gamesBackDescription)
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    stats = await client.get_team_season_stats(team_id)
    return _dump(stats)


@mcp.tool()
async def get_free_agents(
    league_id: int | None = None,
    year: int | None = None,
    size: int = 50,
    position_id: int | None = None,
    verbose: bool = False,
) -> dict:
    """Get free agents/waiver wire players from an ESPN Fantasy Basketball league.

    Args:
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)
        size: Number of players to return (max 50, default 50)
        position_id: Filter by position ID (optional)
        verbose: If True, include full season stats and per-game averages.
                 If False, return only essential fields (id, name, position, ownership) (default False).

    Returns:
        One object: {"count": N, "players": [...]}, never a bare list.
        List of available free agent player dictionaries. availabilityStatus is FREEAGENT (can
        be added now) or WAIVERS (claims process at waiverProcessDateISO; ESPN's "WA" flag),
        with a plain-English availabilityNote. When verbose=False, stats is None.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    players = await client.get_free_agents(size, position_id, verbose)
    return _listing("players", [_dump(player) for player in players])


@mcp.tool()
async def get_transactions(
    limit: int = 25,
    scoring_period: int | None = None,
    team_id: int | None = None,
    include_lineup_changes: bool = False,
    days: int = 14,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Recent league transactions: adds, drops, waiver claims and trades, newest first.

    Use it to answer "why is this player on waivers" (who dropped him and when), "what did my
    opponent change this week", or to see pending waiver claims. ESPN answers for one day per
    request, so by default the last `days` days are searched and merged; `periodsSearched`
    in the response says exactly which. A move older than that needs a larger `days` or its
    `scoring_period`.

    Args:
        limit: Maximum transactions to return (1-200, default 25)
        scoring_period: Only one scoring period (day; 1 = opening night) (optional; overrides
            days)
        days: How many days back to search when scoring_period is not given (1-60, default
            14, i.e. this matchup week and the one before)
        team_id: Only transactions by, or moving a player to/from, this team (optional; NOT
            defaulted from ESPN_TEAM_ID, so the whole league is returned unless you pass one)
        include_lineup_changes: Also return plain lineup saves (ESPN logs every one as a
            ROSTER / FUTURE_ROSTER transaction); off by default to keep the log readable
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        One object: {"count": N, "transactions": [...], "periodsSearched": "..."}, never a
        bare list. List of transactions with type, status (EXECUTED / PENDING / ...), team,
        dates, the players moved (ADD / DROP with names) and a one-line summary. An empty
        list means no moves in periodsSearched, not no moves this season.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    transactions = await client.get_transactions(
        int(limit), scoring_period, team_id, include_lineup_changes, int(days)
    )
    result = _listing("transactions", [_dump(t) for t in transactions])
    if scoring_period:
        result["periodsSearched"] = f"scoring period {scoring_period} only"
    else:
        periods = await client.transaction_periods(int(days))
        result["periodsSearched"] = (
            f"scoring periods {periods[0]}-{periods[-1]} (the last {int(days)} days, through "
            "the day moves made now take effect)"
            if periods
            else "ESPN's current scoring period only (the league status could not be read)"
        )
    if len(transactions) >= int(limit):
        result["periodsSearched"] += f"; stopped at limit={int(limit)}, older moves may be cut"
    return result


@mcp.tool()
async def get_matchups(
    league_id: int | None = None,
    year: int | None = None,
    matchup_period: int | None = None,
    team_id: int | None = None,
) -> dict:
    """Get matchups/schedule for an ESPN Fantasy Basketball league.

    Defaults to the current matchup period and your team (from ESPN_TEAM_ID env var) if not specified.

    Args:
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)
        matchup_period: Matchup period (week) to get matchups for (optional, defaults to the current one).
            Use get_league_settings -> status.currentMatchupPeriod for the current week.
        team_id: Filter to only return matchups for this team (optional, defaults to ESPN_TEAM_ID env var)

    Returns:
        One object: {"count": N, "matchups": [...]}, never a bare list.
        List of matchup dictionaries with home/away teams and scores.
        For the matchup in progress each side has scoreSource: "live" (ESPN's live totals,
        today's finished and in-progress games included) or "final" (end-of-day totals that
        EXCLUDE today's games); scoreNote spells out which, so quote it with the score.
        Category scores are provided in both numeric stat IDs (cumulativeScore) and
        human-readable names (categoryScores) for easier interpretation.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    # Default to team_id from environment if not provided
    team_id = _get_team_id(team_id)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)

    # Convert matchup_period to int if it's a string (MCP client may pass strings)
    if matchup_period is not None:
        matchup_period = int(matchup_period) if isinstance(matchup_period, str) else matchup_period

    matchups = await client.get_matchups(matchup_period, team_id)
    return _listing("matchups", [_dump(matchup, _MATCHUP_EXCLUDE) for matchup in matchups])


@mcp.tool()
async def get_my_current_matchup(
    team_id: int | None = None,
    league_id: int | None = None,
    year: int | None = None,
    verbose: bool = False,
) -> dict | None:
    """Get your current matchup with complete information in a single call.

    This combines multiple pieces of information:
    - Your team's roster for the current week
    - Opponent's roster for the current week
    - Current category scores (with human-readable names)
    - The week/scoring period

    This replaces the need for 3 separate calls (get_matchups, get_team_roster × 2).

    Args:
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)
        verbose: If True, include season totals in each player's stats as well.
                 If False (default), rosters still carry per-game averages (points, rebounds,
                 assists, ..., gamesPlayed), injury status/details and today's game; only the
                 season totals block is omitted.

    Returns:
        Dictionary with complete matchup information including:
        - matchupId: Matchup ID
        - scoringPeriod: Current scoring period/week
        - yourTeam: Your team's matchup data (scores, games played)
        - opponentTeam: Opponent's matchup data (scores, games played)
        - yourRoster: Your team's roster today, with per-game averages (season totals only if verbose=True)
        - opponentRoster: Opponent's roster today, same shape
        - yourTeam.categoryWins/Losses/Ties: categories led, trailed and tied so far this week
        - A roster's note says when the lineup is locked and, per the league's lineupLockRule,
          whether the next day's lineup (daily lock; read it with
          get_team_roster(scoring_period=...)) or the next matchup period is the first chance
          to change it (weekly lock)
        - staleEntriesRemoved (per roster): players ESPN still listed but who were dropped
        - droppedStillInLineup (per roster, and true on the entry): dropped players kept
          because they are locked into a starting slot for the rest of this week (weekly
          lock) and still score for that team
        - scoreSource on each team ("live" or "final") and scoreNote: "live" scores include
          games finished or in progress today; "final" are ESPN's end-of-day totals, which
          EXCLUDE today's games, so the category record is as of yesterday. Always say which
          one you are quoting
        - winner: Winner determination (if available)
        - playoff: Whether this is a playoff matchup
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if not team_id:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID env var."
        )

    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    matchup = await client.get_my_current_matchup(team_id, verbose)

    if matchup is None:
        return None

    return _dump(matchup, _CURRENT_MATCHUP_EXCLUDE)


@mcp.tool()
async def get_nba_schedule(date: str | None = None) -> dict:
    """Get NBA schedule for a specific date.

    Args:
        date: Date in YYYY-MM-DD format (optional, defaults to today)

    Returns:
        One object: {"count": N, "games": [...]}, never a bare list.
        List of NBA game dictionaries with teams, times, and details
    """
    # Create a temporary client just for NBA API access
    # Dummy league ID; the NBA schedule endpoint does not use league or season
    client = ESPNFantasyBasketballClient(1, _default_season())
    games = await client.get_nba_schedule(date)
    return _listing("games", [_dump(game) for game in games])


@mcp.tool()
async def get_draft_status(
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Get current draft status including all picks and progress.

    Args:
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with draft status, picks, and current state
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    draft_status = await client.get_draft_status()
    return _dump(draft_status)


@mcp.tool()
async def should_i_bid(
    current_player_id: int,
    team_id: int | None = None,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Get recommendation on whether to bid for the current player being nominated.

    Args:
        current_player_id: ID of player currently being nominated
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with bid recommendation, suggested amount, and reasoning
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    recommendation = await client.get_draft_recommendation(team_id, current_player_id)
    return _dump(recommendation)


@mcp.tool()
async def who_should_i_target_next(
    team_id: int | None = None,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Get recommendation on which player to target/nominate next.

    Args:
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with player recommendation and reasoning
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    recommendation = await client.get_draft_recommendation(team_id, None)
    return _dump(recommendation)


@mcp.tool()
async def analyze_my_draft_strategy(
    team_id: int | None = None,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Analyze your current draft strategy and spending patterns.

    Args:
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with punt strategy analysis, spending summary, and recommendations
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)

    # Get team summary and strategy analysis
    team_summary = await client.get_team_draft_summary(team_id)
    punt_analysis = await client.analyze_punt_strategy(team_id)

    remaining_slots = team_summary.remainingSlots
    if remaining_slots is None:
        remaining_slots = max(0, team_summary.rosterSize - team_summary.playersCount)

    return {
        "team_summary": _dump(team_summary),
        "punt_analysis": punt_analysis,
        "budget_per_remaining_player": round(
            team_summary.remainingBudget / max(1, remaining_slots), 2
        ),
    }


@mcp.tool()
async def get_available_players(
    league_id: int | None = None,
    year: int | None = None,
    limit: int = 50,
) -> dict:
    """Get top available players for the draft with auction values.

    Args:
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)
        limit: Number of players to return (default 50)

    Returns:
        One object: {"count": N, "players": [...]}, never a bare list.
        List of available player dictionaries with auction values and rankings
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    players = await client.get_available_players(limit)
    return _listing("players", [_dump(player) for player in players])


@mcp.tool()
async def get_player_stats(
    player_id: int | list[int],
    league_id: int | None = None,
    year: int | None = None,
    timeframe: str = "season",
) -> dict:
    """Get comprehensive player statistics for one or more players.

    Can be called with a single player ID (returns dict) or a list of player IDs
    (returns list[dict]). Using a list is more efficient as it makes a single
    API request for all players.

    Args:
        player_id: ESPN player ID (int) or list of player IDs (list[int])
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)
        timeframe: Time period - "season", "projections", "last_7", "last_30"

    Returns:
        One stats object for a single ID; {"count": N, "players": [...]} for a list of IDs.
        Dictionary with player statistics if single ID provided,
        list of dictionaries if list provided
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)

    # Return single dict or list of dicts based on input type
    if isinstance(player_id, int):
        stats = await client.get_player_stats(player_id, timeframe)
        return _dump(stats)
    stats_list = await client.get_player_stats(player_id, timeframe)
    return _listing("players", [_dump(s) for s in stats_list])


@mcp.tool()
async def compare_players(
    player_ids: list[int],
    league_id: int | None = None,
    year: int | None = None,
    categories: list[str] | None = None,
    timeframe: str = "season",
) -> dict:
    """Compare multiple players across statistical categories, on one basis at a time.

    `players` and `winner_by_category` use `timeframe` (season actuals by default). `bases`
    carries the same players on season, projections and the requested timeframe side by side,
    so never compare one player's actuals with another's projection.

    Args:
        player_ids: List of ESPN player IDs to compare
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)
        categories: List of categories to compare (optional, defaults to 9-cat)

    Returns:
        Dictionary with detailed player comparison and winner by category
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    comparison = await client.compare_players(player_ids, categories, timeframe)
    return _dump(comparison)


@mcp.tool()
async def analyze_trade_proposal(
    your_player_ids: list[int],
    their_player_ids: list[int],
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Analyze a trade proposal using comprehensive statistical analysis.

    Args:
        your_player_ids: List of player IDs you would trade away
        their_player_ids: List of player IDs you would receive
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with trade analysis, recommendation, and category impact
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    analysis = await client.analyze_trade_proposal(your_player_ids, their_player_ids)
    return _dump(analysis)


@mcp.tool()
async def get_trending_players(
    league_id: int | None = None,
    year: int | None = None,
    direction: str = "up",
    limit: int = 20,
) -> dict:
    """Get players trending up or down in adds/drops for waiver wire intelligence.

    Args:
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)
        direction: Trending direction - "up" or "down"
        limit: Number of players to return (default 20)

    Returns:
        One object: {"count": N, "players": [...]}, never a bare list.
        List of trending player dictionaries with add/drop percentages and reasons
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    trending = await client.get_trending_players(direction, limit)
    return _listing("players", [_dump(player) for player in trending])


@mcp.tool()
async def get_roster_schedule(
    team_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    matchup_period: int | None = None,
    player_ids: list[int] | None = None,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Get game schedule summary for all players on your fantasy roster.

    This helps you see how many games each of your players has in the upcoming week(s),
    which is crucial for setting your lineup and making roster decisions.

    When matchup_period is given, "this week" and "next week" are that matchup period and
    the next one, using the league's own period-to-date mapping (so a short opening week or
    a two-week All-Star period is handled). Otherwise they are the Monday-to-Sunday week
    containing start_date and the week after. The windows used are returned as
    thisWeek / nextWeek.

    Pass player_ids to list streaming candidates (free agents or other teams' players) next
    to your roster; they are marked includedInTotals=False and left out of the team totals.
    For candidates only, use get_player_schedule.

    Args:
        team_id: Your fantasy team ID (optional, uses ESPN_TEAM_ID env var)
        start_date: Start date in YYYY-MM-DD format (optional, defaults to today)
        end_date: End date in YYYY-MM-DD format (optional, defaults to 7 days from start)
        matchup_period: Matchup period (week) to summarize (optional; overrides the dates).
            Use get_league_settings -> status.currentMatchupPeriod for the current week.
        player_ids: Extra ESPN player IDs to include for comparison (optional; use
            search_players to find IDs)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with schedule summary including:
        - thisWeek / nextWeek: the [first_day, last_day] windows counted
        - gamesThisWeek / gamesNextWeek per player, with dates, opponents, and tip-off times
        - totalGamesThisWeek / totalGamesNextWeek / averageGamesPerPlayer over rostered players
        - scoringPeriod: The matchup period this schedule represents
    """
    from datetime import datetime, timedelta

    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if not team_id:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID env var."
        )

    # Default dates if not provided
    if not start_date:
        start_date = datetime.now().strftime("%Y-%m-%d")
    if not end_date:
        end_date = (datetime.fromisoformat(start_date) + timedelta(days=7)).strftime("%Y-%m-%d")

    extra_ids = _coerce_player_ids(player_ids) if player_ids else None

    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    schedule_summary = await client.get_roster_schedule_summary(
        team_id, start_date, end_date, matchup_period, extra_player_ids=extra_ids
    )
    return _dump(schedule_summary)


def _coerce_player_ids(player_ids: list) -> list[int]:
    """MCP clients sometimes send numbers as strings; accept both, reject anything else."""
    coerced: list[int] = []
    for pid in player_ids:
        try:
            coerced.append(int(pid))
        except (TypeError, ValueError) as e:
            raise ValueError(f"Invalid player ID {pid!r}: must be an integer") from e
    return coerced


@mcp.tool()
async def get_player_schedule(
    player_ids: list[int],
    matchup_period: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """How many games specific players have this matchup period and next, by ESPN player ID.

    Use this for streaming candidates and trade targets who are not on your roster: it
    answers "how many games does this free agent have left this week" directly instead of
    inferring from other teams' players. Find IDs with search_players.

    Windows work like get_roster_schedule: with matchup_period, "this week" is that matchup
    period and "next week" the following one (league's own period dates); otherwise the
    Monday-to-Sunday week containing start_date and the week after.

    Args:
        player_ids: ESPN player IDs (1-50). Unknown IDs are listed with a note and zero games.
        matchup_period: Matchup period (week) to count (optional; overrides the dates).
            Use get_league_settings -> status.currentMatchupPeriod for the current week.
        start_date: Start date in YYYY-MM-DD format (optional, defaults to today)
        end_date: End date in YYYY-MM-DD format (optional, defaults to 7 days from start)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with thisWeek / nextWeek windows, per-player games (dates, opponents,
        tip-off times, gamesThisWeek, gamesNextWeek) and totals over the listed players.
        teamId is null because this is not a roster.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    if not player_ids:
        raise ValueError("player_ids is required (one or more ESPN player IDs)")
    ids = _coerce_player_ids(player_ids)
    if matchup_period is not None:
        matchup_period = int(matchup_period) if isinstance(matchup_period, str) else matchup_period

    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    summary = await client.get_players_schedule_summary(ids, start_date, end_date, matchup_period)
    return _dump(summary)


@mcp.tool()
async def analyze_matchup(
    team_id: int | None = None,
    matchup_period: int | None = None,
    basis: str = "blend",
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Analyze a matchup and provide strategic recommendations.

    `basis` chooses the per-game numbers used for BOTH teams: "blend" (default: ESPN's
    projections mixed with this season's actuals, equal weight once a player has 10 games and
    less season weight before that), "projections" (ESPN's rest-of-season projections alone,
    which have run 10-13% above what players actually averaged), "season" (actuals), "last_7",
    "last_15", "last_30", or "blend" (mean of projections and season). The response says which
    basis it used, lists players who fell back to projections, and gives every player's season,
    projected and basis per-game lines side by side. Rosters are today's players (the same
    get_team_roster returns) plus pending adds: an add made after today's games started is
    on the roster for the period it takes effect (status.transactionScoringPeriod), not
    today's, and is included with games counted from that day; rosterSource names them.

    By default, analyzes your next matchup (current week + 1). Can also analyze
    any other matchup period by specifying matchup_period.

    This provides comprehensive analysis including:
    - Category win/loss projections based on games remaining and player stats
    - Close categories where lineup decisions matter most
    - Player recommendations prioritized by which categories you need
    - Games remaining analysis for both teams
    - Strategic notes and recommendations

    Args:
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        matchup_period: Matchup period to analyze (optional, defaults to next matchup).
                       Use None for next matchup, or specify a period number (e.g., 1, 2, 3...)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with comprehensive matchup analysis including:
        - categoryProjections: Projections for each category with current/projected scores
        - categoriesWinning: Categories you're projected to win
        - categoriesLosing: Categories you're projected to lose
        - closeCategories: Categories that are close; each projection carries the
          closeThreshold used and a closenessRule explaining it (per-category margins for
          counting stats, made-shot equivalents for percentages)
        - playerRecommendations: every non-IR player, sorted by priority (players in the IR
          slot are not start/sit candidates; they appear only in expectedGamesBreakdown).
          availabilityNote is present only when a player's games are discounted (OUT with a
          return date, bench under a weekly lock, pending add); a healthy or day-to-day
          player counted in full has none. Priority is driven by
          close categories (closeCategoriesHelped / closeCategoriesHurt); hurting a category
          already projected lost by a wide margin is not penalised. Each reasoning carries the
          per-game numbers behind it.
        - projectionMethod: how the projections are built (per-game averages x expected
          remaining games; a point estimate, with the range in outcomeRange). An OUT player with a reported return date
          inside the window keeps the games on and after that date; injuryReturnDateType says
          whether a date is "reported", a next-game "placeholder" or comes with "no_timetable",
          and only a reported one counts. In a weekly-lock league
          only starting slots count: bench players' games never reach the score, so they are
          listed under benchPlayersNotCounted and each player carries gamesInProjection /
          countsInProjection next to expectedGames (what he would play if started)
        - yourGamesRemaining / yourExpectedGames and expectedGamesBreakdown: scheduled games
          not yet played, the counted figure, and one line per discounted player explaining
          the gap (same for the opponent)
        - opponentPlayers: the opponent's roster as the projection sees it (games remaining,
          availability, injury detail, projected per-game numbers)
        - per-game lines (basisPerGame, seasonPerGame, projectedPerGame) carry made/attempted
          shots beside FG% and FT%, each player has projectedTotals (per-game x games
          counted), and percentage categoryProjections carry the made/attempted behind the
          current and projected values, so the FG% / FT% arithmetic can be checked
        - currentCategoryWins/Losses/Ties: Current category record
        - scoreSource / scoreNote: whether the current scores are ESPN's live totals or its
          end-of-day totals. End-of-day totals exclude every game played today, so those
          games are projected (started or not) instead of read from the score, and the
          current record is as of yesterday; scoreNote says how many games that is per side
        - a dropped player still locked into a weekly lineup is kept on his team's roster
          (droppedStillInLineup on opponentPlayers / roster entries): he scores until the
          week ends
        - projectedCategoryWins/Losses: Projected category record
        - alternateBasis / alternateProjectedRecord / basisDisagreements: the projection
          re-run on the other everyday basis (season actuals vs ESPN projections) and the
          categories where the two give a different result or one calls close and the other
          clear; each categoryProjection carries alternateResult / alternateCloseness /
          basesAgree. Treat a call the bases disagree on as uncertain.
        - range of outcomes: each categoryProjection carries yourRange / opponentRange (the
          central 80% interval for each team's final value), leadStdDev, and winProbability /
          tieProbability / lossProbability. outcomeRange gives matchupWinProbability (also
          tie and loss), expectedCategoryWins/Losses/Ties, mostLikelyRecords, tossUpCategories
          (35-65% to win), varianceSource (how many players' spreads come from their own game
          logs) and method. These are estimates from a normal approximation built on each
          player's game-to-game spread, NOT a simulation; matchupWinProbability treats
          categories as independent and is somewhat overconfident. Quote them as estimates.
        - outcomeRange.standingsUnit / standingsNote: whether this league's standings count
          every category ("categories": quote expectedCategoryWins, not the matchup win
          probability) or one result per matchup ("matchups")
        - outcomeRange.returnScenarios: for each player on either team listed OUT with a
          return date inside the window whose games the projection does not count (ESPN's
          next-game placeholder, a date whose note says there is no timetable, or a date
          already passed), the record, expected category wins and matchup win probability if
          he plays from that date. Also in strategyNotes
        - lowerIsBetter: true for turnovers (the lower total wins); currentLead and
          projectedLead are flipped for such a category so that positive is always good
        - strategyNotes: Strategic recommendations
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )

    # Convert matchup_period to int if it's a string (MCP client may pass strings)
    if matchup_period is not None:
        matchup_period = int(matchup_period) if isinstance(matchup_period, str) else matchup_period

    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    analysis = await client.analyze_matchup(team_id, matchup_period, basis)
    return _dump(analysis)


@mcp.tool()
async def review_matchup(
    team_id: int | None = None,
    matchup_period: int | None = None,
    basis: str = "blend",
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Review a matchup week after the fact: what each player actually did, against what the
    per-game numbers expected. Use it for "why was the projection off", "why did I lose
    rebounds", "who let me down this week" and "what did my bench leave on the table".

    It rebuilds the week from ESPN's records: the lineup each team had on each day, and every
    player's box-score line for that day. Only days in a starting slot count, exactly as the
    matchup is scored. Expected totals are the per-game line on `basis` times the games his
    NBA team played on those days. Everything in the response is ESPN data or arithmetic on
    it; nothing is estimated. It makes about ten ESPN requests, so use it for one week at a
    time.

    Args:
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        matchup_period: Matchup period (week) to review (optional). Defaults to the most
            recent one with a finished day: the current week, or last week when asked on the
            first day of a new one. Use get_league_settings for the period numbers.
        basis: per-game numbers for the expected side: blend (default), projections, season,
            last_7, last_15 or last_30. These are TODAY's numbers, so season averages already
            include the reviewed games and understate how surprising the week was.
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        Dictionary with:
        - matchupPeriod, window, daysReviewed, complete (false while the week is in progress
          or its last day is not final; a game in progress may be partial)
        - categories: per scoring category, yourActual / opponentActual (from box scores),
          yourExpected / opponentExpected, actualResult, expectedResult and asExpected. For
          counting categories, actual - expected is split per side into gamesEffect (per-game
          line x games missed) and performanceEffect (output in the games played vs the line)
        - actualRecord / expectedRecord: W-L-T over the categories
        - yourTeam / opponentTeam: gamesScheduled, gamesPlayed, gamesMissed, actual and
          expected totals (with made/attempted shots), ESPN's own scoreReported with its
          scoreSource, and unreconciled (scoreReported - actual, only where they differ: a
          stat correction, a day ESPN has not scored yet, or a lineup the review cannot see)
        - players (per team): slots by day ("UTIL x7", "BENCH x3, PG x4"), gamesScheduled /
          gamesPlayed / gamesMissed while starting, actual and expected totals, the perGame
          line used, pointsVsExpected, benchGamesPlayed / benchActual (games played on the
          bench or IR, which did not count), droppedStillInLineup, and scheduleNote (set
          for a player who changed NBA teams: games he missed for the earlier team are not
          seen, so his gamesMissed can be too low)
        - notes: the categories that flipped, who missed games, the biggest scoring gaps and
          what the benches left unused
        - method: the arithmetic and its caveats in one paragraph
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    if matchup_period is not None:
        matchup_period = int(matchup_period) if isinstance(matchup_period, str) else matchup_period

    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    review = await review_matchup_impl(client, team_id, matchup_period, basis)
    return _dump(review)


@mcp.tool()
async def backtest_projections(
    matchup_periods: list[int] | None = None,
    bases: list[str] | None = None,
    universes: list[str] | None = None,
    games_factor: float = 1.0,
    reshuffles: int = 10,
    detail: bool = False,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """How accurate have the matchup projections been? Replays every finished matchup week
    for EVERY team in the league and scores the projection against what happened. Use it for
    "how good are these projections", "which basis should I trust" and "are the win
    probabilities honest".

    For each finished week it rebuilds each player's per-game line from his games BEFORE that
    week (never today's averages), projects every team from the lineup it really started (line
    x the games his NBA team played on his starting days), and compares with the box scores.
    The whole league is used, not just your matchups: the real pairings ("league"), every
    pair of teams each week ("allPlay"), and hypothetical teams made by dealing each week's
    started players at random ("shuffled"). Read-only. It makes roughly one ESPN request per
    day of the season so far, so expect it to take a while; call it once, not per question.

    Args:
        matchup_periods: Only these matchup periods (optional; default: every finished one)
        bases: Per-game bases to test (optional; default: all). Rebuilt as of each week:
            season, last_7, last_15, last_30, prior_season (last season's average),
            season_shrunk (season to date pulled toward last season's). Hindsight, shown for
            reference only: projections and blend, which need ESPN's projection and only
            today's exists. season is always included as the yardstick
        universes: league, allPlay, shuffled (optional; default: all three)
        games_factor: Count each scheduled game as this share of a game (default 1.0: every
            starter plays every game, which is what analyze_matchup assumes for a healthy
            player). Try the gamesPlayedRate a first run reports to see how much of the
            overconfidence is games missed
        reshuffles: How many times each week's players are dealt into hypothetical teams
            (1-25, default 10)
        detail: Include the per-category table for every basis, not just season (default
            false; the full table is large)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (optional)

    Returns:
        Dictionary with season, source, matchupPeriods, categories, gamesFactor, notes,
        method, reconciliation (box scores against ESPN's own matchup scores: the check
        that the lineups and logs were read correctly) and universes. Each universe has
        matchups, teamWeeks, gamesScheduled / gamesPlayed / gamesPlayedRate for starters,
        weeks (per matchup period: accuracy by basis) and bases. Each basis has
        categoryCalls / categoryCallsCorrect / categoryAccuracy with accuracyRange (a 90%
        range from resampling whole weeks), accuracyVsSeason with its range (a range that
        excludes 0 is a real difference), brierScore (lower is better; 0.25 is a coin flip),
        calibration (what the win probability said against how often it came true),
        matchupAccuracy, meanAbsCategoryWinError, intervalCoverage (share of team totals
        inside the 80% range; 0.80 is the target), playerWeeksOnFallback /
        playerWeeksWithoutLine, hindsight, and categories (accuracy, actualOverProjected,
        perGameActualOverLine, intervalCoverage per category).
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    if not 1 <= int(reshuffles) <= 25:
        raise ValueError("reshuffles must be between 1 and 25")
    periods: list[int] | None = None
    if matchup_periods:
        try:
            periods = [int(p) for p in matchup_periods]
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"Invalid matchup_periods {matchup_periods!r}: must be integers"
            ) from e

    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    data = await collect_league_data(client, periods)
    report = run_backtest(
        data,
        bases=bases or None,
        universes=universes or None,
        games_factor=float(games_factor),
        reshuffles=int(reshuffles),
    )
    if not detail:
        for universe in report.universes:
            for basis in universe.bases:
                if basis.basis != REFERENCE_BASIS:
                    basis.categories = []
    return _dump(report)


@mcp.tool()
async def simulate_roster_move(
    drop_ids: list[int] | None = None,
    add_ids: list[int] | None = None,
    start_ids: list[int] | None = None,
    sit_ids: list[int] | None = None,
    absent_ids: list[int] | None = None,
    missed_games: dict[str, int] | None = None,
    team_id: int | None = None,
    matchup_period: int | None = None,
    basis: str = "blend",
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """What if I drop X and add Y, start A and sit B, or C does not play? Re-run the matchup
    projection and return the deltas.

    Runs analyze_matchup twice, before and after the hypothetical move, on ONE basis for both
    teams, and reports per-category deltas, which categories flip (loss -> win etc.), the
    change in expected games, how the added players project, and whether the move is legal
    (roster size, position limits, acquisitions left, waiver status). Use this instead of
    adding and subtracting per-game numbers by hand.

    Each added player takes a dropped starter's slot when that slot can still be filled (the
    week has not started, or ESPN says the slot is not locked); otherwise he goes to the
    bench. In a weekly-lock league bench games do not score, so such an add changes nothing
    this period and the summary says so; drop a starter, or name him in start_ids, to see
    the real swap.

    Lineup changes: start_ids[i] takes sit_ids[i]'s starting slot when eligible and the sat
    player goes to the bench ("start Sheppard, sit Dunn" is start_ids=[Sheppard],
    sit_ids=[Dunn]). An unpaired start fills an open starting slot he is eligible for; an
    unpaired sit frees his slot. A player in add_ids may also appear in start_ids. Anything
    that cannot be done as asked is listed in lineupWarnings and skipped; a change to a slot
    ESPN has locked for the period is simulated but flagged. Pending adds (players ESPN lists
    on the roster for the period an add made now takes effect) are on the roster.

    Absences ("what if he does not play"): absent_ids lose every remaining game in the
    window; missed_games gives the number of games a player misses, counted from his next
    one. Slots are unchanged, so an absent starter is a dead slot in the after projection;
    combine with start_ids / sit_ids to see the replacement.

    Legality (roster size, position limits, acquisitions) is checked only when there are
    adds or drops; a lineup-only or absence-only what-if carries no legality section.

    Args:
        drop_ids: ESPN player IDs to drop from your roster (optional)
        add_ids: ESPN player IDs to add (free agents or waiver players; use search_players)
        start_ids: ESPN player IDs to move into starting slots (optional)
        sit_ids: ESPN player IDs to move to the bench, paired with start_ids by position
            (optional)
        absent_ids: ESPN player IDs simulated as missing every remaining game (optional)
        missed_games: {"<player_id>": games_missed} for partial absences, e.g. {"4278104": 2}
            (optional; keys are player IDs as strings, as JSON requires)
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        matchup_period: Matchup period to project (optional, defaults to the next one, like
            analyze_matchup; pass the current period for this week)
        basis: blend (default), projections, season, last_7, last_15 or last_30
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (optional)

    Returns:
        Dictionary with dropped/added names, placements (which slot each added player was
        given), started / benched / lineupChanges / lineupWarnings, absences,
        projectedRecordBefore/After, matchupWinProbabilityBefore/After and
        expectedCategoryWinsBefore/After (estimates; see analyze_matchup's outcomeRange),
        alternateBasis with alternateProjectedRecordBefore/After and
        alternateExpectedCategoryWinsBefore/After (the same move on season actuals when the
        simulation used ESPN projections, and the reverse: a second opinion),
        categoryDeltas (before, after, delta, result, closeness and winProbability
        before/after, and your
        projected made/attempted before and after for FG% and FT%), categoriesFlipped,
        addedPlayers (their projection lines, games and projectedTotals), legality (its
        warnings are repeated in the summary), and a summary (which also warns when an added
        player's ESPN projection is far from his season actuals). To compare several free
        agents, use rank_streamers instead of calling this once per player.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    drops = _coerce_player_ids(drop_ids) if drop_ids else []
    adds = _coerce_player_ids(add_ids) if add_ids else []
    starts = _coerce_player_ids(start_ids) if start_ids else []
    sits = _coerce_player_ids(sit_ids) if sit_ids else []
    absents = _coerce_player_ids(absent_ids) if absent_ids else []
    missed: dict[int, int] = {}
    for raw_pid, raw_games in (missed_games or {}).items():
        [pid] = _coerce_player_ids([raw_pid])
        try:
            games = int(raw_games)
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"missed_games[{raw_pid!r}] must be an integer, got {raw_games!r}"
            ) from e
        missed[pid] = games
    if matchup_period is not None:
        matchup_period = int(matchup_period) if isinstance(matchup_period, str) else matchup_period
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    result = await client.simulate_roster_move(
        team_id,
        drops,
        adds,
        matchup_period,
        basis,
        start_ids=starts,
        sit_ids=sits,
        absent_ids=absents,
        missed_games=missed,
    )
    return _dump(result)


@mcp.tool()
async def rank_streamers(
    drop_id: int | None = None,
    candidate_ids: list[int] | None = None,
    team_id: int | None = None,
    matchup_period: int | None = None,
    basis: str = "blend",
    pool_size: int = 25,
    top: int = 10,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Which free agent helps this matchup most? Rank streamers in one call.

    Swaps each candidate in for `drop_id`, re-runs the matchup projection (same arithmetic
    and basis as analyze_matchup) and ranks the candidates by the change in expected category
    wins when the league's standings count every category, otherwise by the change in matchup
    win probability (`rankedBy` says which). Use this instead of calling simulate_roster_move
    once per free agent. Each candidate is tried in every sensible slot and shown at his best:
    the dropped player's starting slot, or (weekly-lock leagues) any starting slot he is
    eligible for, with `placement` naming the starter he displaces. Slots ESPN has locked for
    a week in progress are left alone. Read-only: nothing is added or dropped on ESPN.

    Args:
        drop_id: The player you would drop (ESPN player ID). Optional: without it each
            candidate is simply added, which needs an open roster spot
        candidate_ids: Specific players to rank (ESPN player IDs, at most 50). Optional:
            defaults to the `pool_size` most-owned free agents
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        matchup_period: Matchup period to rank for (optional, defaults to the next one, like
            analyze_matchup; pass the current period for this week)
        basis: blend (default), projections, season, last_7, last_15 or last_30
        pool_size: How many of the most-owned free agents to consider when candidate_ids is
            not given (1-50, default 25)
        top: How many ranked options to return (1-50, default 10)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (optional)

    Returns:
        Dictionary with dropped, rankedBy, baselineProjectedRecord,
        baselineExpectedCategoryWins, baselineMatchupWinProbability, candidatesConsidered,
        notes, projectionMethod and options, best first. Each option has playerId,
        playerName, proTeam, position, percentOwned, availability (his health),
        availabilityStatus (FREEAGENT: can be added now; WAIVERS: the add is a claim that goes
        by waiver order; ONTEAM: on another fantasy team), waiverProcessDateISO (when a waiver
        claim would process), availabilityNote, gamesThisPeriod (scheduled games left in the
        period), expectedGames (for a player on waivers, games before the claim processes are
        not counted), gamesInProjection (0 if he would sit on the
        bench under a weekly lock), placement, projectedRecord, expectedCategoryWins and
        matchupWinProbability with their deltas against your roster as it is,
        categoriesFlipped, winProbabilityChanges (per category, when it moves 3 points or
        more), alternateBasis / alternateExpectedCategoryWinsDelta (the same swap on season
        actuals when the ranking used ESPN projections, and the reverse), perGame,
        seasonGamesPlayed, projectionNote (set when ESPN's projection and his
        season actuals are far apart) and canAdd / legalityNotes (roster rules, position
        limits, acquisition limit). The probabilities are estimates from a normal
        approximation; see analyze_matchup's outcomeRange.method.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    drop = _coerce_player_ids([drop_id])[0] if drop_id is not None else None
    candidates = _coerce_player_ids(candidate_ids) if candidate_ids else None
    if matchup_period is not None:
        matchup_period = int(matchup_period) if isinstance(matchup_period, str) else matchup_period
    pool_size = int(pool_size) if isinstance(pool_size, str) else pool_size
    top = int(top) if isinstance(top, str) else top
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    result = await client.rank_streamers(
        team_id, drop, candidates, matchup_period, basis, pool_size, top
    )
    return _dump(result)


@mcp.tool()
async def optimize_lineup(
    team_id: int | None = None,
    matchup_period: int | None = None,
    basis: str = "blend",
    top: int = 3,
    exclude_ids: list[int] | None = None,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Which starting lineup projects best? Evaluate every valid lineup and rank them.

    For a weekly-lock league (bench games do not score) this tries every assignment of your
    players to the starting slots that respects position eligibility, runs the matchup
    projection on each (same arithmetic as analyze_matchup, same basis for both teams), and
    ranks them by projected category wins, then ties, then clipped margins (`scoring` spells
    it out). Players whose slot ESPN has locked for the period in progress stay put; players
    with no playable games (OUT all week, on IR, no games) are never started unless a slot
    would otherwise be empty. Each option lists the lineup, the bench, the projected record,
    the categories won and lost, and the changes from the current lineup ("start X (3 games)
    for Y (1 game)"). In a daily-lock league the lineup does not change the projection and
    the current lineup is returned with a note.

    To get the best lineup WITHOUT a player (you expect him to sit, or do not trust his
    return date), pass his ID in exclude_ids: he is never given a starting slot, not even to
    fill an empty one, and every option is a full projection without him. A player whose
    starting slot ESPN has already locked cannot be benched; the notes say so.

    Args:
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        matchup_period: Matchup period to optimise for (optional, defaults to the next one,
            like analyze_matchup; pass the current period for this week)
        basis: blend (default), projections, season, last_7, last_15 or last_30
        top: How many lineups to return, best first (1-10, default 3)
        exclude_ids: ESPN player IDs on your roster that must not start (optional; use
            search_players for IDs)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (optional)

    Returns:
        Dictionary with currentProjectedRecord, currentLineup, currentIsBest (false when the
        current lineup starts an excluded player), options (rank, projectedRecord, score,
        matchupWinProbability and expectedCategoryWins (estimates, not used for ranking),
        categoriesWon/Lost, closeCategories, expectedGames, lineup, bench, changes,
        isCurrent), lineupsEvaluated, fixedPlayers, excludedPlayers, scoring, searchNote
        (when the search was limited), notes and projectionMethod.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    if matchup_period is not None:
        matchup_period = int(matchup_period) if isinstance(matchup_period, str) else matchup_period
    top = int(top) if isinstance(top, str) else top
    excluded = _coerce_player_ids(exclude_ids) if exclude_ids else []
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    result = await client.optimize_lineup(team_id, matchup_period, basis, top, exclude_ids=excluded)
    return _dump(result)


@mcp.tool()
async def can_add_player(
    add_ids: list[int],
    drop_ids: list[int] | None = None,
    team_id: int | None = None,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Is this add (with optional drops) allowed under the league's roster rules?

    Checks roster size against the league's non-IR roster limit, each position's count
    against the position limits (e.g. "max 4 centers"), acquisitions left this matchup
    period, and whether each player is a free agent, on waivers, or owned. Counts use the
    roster for the scoring period an add made now takes effect (rosterNote says which), so a
    pending add is counted and reported as already on your roster. Position counts
    are given both by primary position and by slot eligibility, before and after the move,
    because ESPN does not document which one it enforces for basketball. The verdict uses
    primary positions unless ESPN_POSITION_LIMIT_BASIS=eligibility is set; a warning says
    when only the eligibility count would break a limit, and positionLimitEvidence reports
    what the current roster proves (a roster ESPN already accepted that exceeds a limit by
    eligibility means eligibility is not the rule). If ESPN rejects an add this tool allowed,
    that settles it: set ESPN_POSITION_LIMIT_BASIS=eligibility.

    Args:
        add_ids: ESPN player IDs to add (use search_players to find them)
        drop_ids: ESPN player IDs to drop at the same time (optional)
        team_id: Your team ID (optional, uses ESPN_TEAM_ID env var)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (optional)

    Returns:
        Dictionary with canMake, reasons (why not), warnings, roster sizes, position counts
        now and after the move by primary position and by eligibility, the position limits,
        positionLimitBasisSetting / positionLimitBasis / positionLimitEvidence, acquisitions
        remaining, and each added player's availability.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    team_id = _get_team_id(team_id)
    if team_id is None:
        raise ValueError(
            "team_id is required. Provide it as a parameter or set ESPN_TEAM_ID environment variable."
        )
    if not add_ids:
        raise ValueError("add_ids is required (one or more ESPN player IDs)")
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    result = await client.check_roster_move(
        team_id, _coerce_player_ids(add_ids), _coerce_player_ids(drop_ids) if drop_ids else []
    )
    return _dump(result)


@mcp.tool()
async def search_players(
    query: str,
    limit: int = 5,
    include_league_status: bool = True,
    league_id: int | None = None,
    year: int | None = None,
) -> dict:
    """Find ESPN player IDs by name. Use this before any tool that needs a player_id.

    Matching is forgiving: last name only ("Jokic"), partial first names ("steph curry"),
    accents ("Dončić"), and small typos all work. Results are sorted best match first.

    Args:
        query: Player name or part of one
        limit: Maximum number of matches to return (1-25, default 5)
        include_league_status: Also report whether each match is a free agent in your league
            or which fantasy team owns them (default True; costs one extra request)
        league_id: ESPN Fantasy Basketball league ID (optional, uses ESPN_LEAGUE_ID env var)
        year: ESPN season ID, the year the season ends in (e.g., 2027 for 2026-27) (optional, uses ESPN_YEAR env var or defaults to the current season)

    Returns:
        One object: {"count": N, "matches": [...]}, never a bare list.
        List of matches with playerId, fullName, matchScore (1.0 = exact), defaultPosition,
        proTeamAbbrev ("FA" if unsigned), injuryStatus, and when include_league_status is set:
        isFreeAgent, fantasyTeamId, fantasyTeamName, percentOwned.
    """
    league_id, year, espn_s2, swid = _get_espn_credentials(league_id, year)
    client = ESPNFantasyBasketballClient(league_id, year, espn_s2, swid)
    results = await client.search_players(query, limit, include_league_status)
    return _listing("matches", [_dump(r) for r in results])


def main() -> None:
    """Run the server over the transport named by MCP_TRANSPORT.

    * ``stdio`` (default): for Claude Desktop and Claude Code on the same machine.
    * ``streamable-http``: for use as a remote MCP server (claude.ai, the Claude mobile app).
      Requires ``MCP_AUTH_TOKEN``; see ``espn_fantasy_basketball_mcp/http_transport.py``.
    """
    transport = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport in ("streamable-http", "http"):
        from espn_fantasy_basketball_mcp.http_transport import HttpConfig, run_http

        try:
            config = HttpConfig.from_env()
        except ValueError as exc:
            raise SystemExit(f"Configuration error: {exc}") from None
        run_http(mcp, config)
    else:
        raise SystemExit(
            f"Unknown MCP_TRANSPORT={transport!r}. Use 'stdio' (default) or 'streamable-http'."
        )


if __name__ == "__main__":
    main()
