"""The three follow-ups to the 2026-11-29 projection miss:

1. review_matchup: a matchup week rebuilt from each day's lineup and each player's box score,
   against what the per-game numbers expected. Before it, "why was the projection off" could
   only be estimated from rolling averages.
2. get_transactions searched one day: ESPN's mTransactions2 answers for a single scoring
   period per request, so a drop made yesterday was missing from the default call.
3. The default basis is a sample-weighted blend rather than ESPN's projections alone, which
   ran 10-13% above what the same players had actually averaged.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import pytest

from espn_fantasy_basketball import analyze_matchup as analyze_matchup_tool
from espn_fantasy_basketball import get_transactions as get_transactions_tool
from espn_fantasy_basketball import review_matchup as review_matchup_tool
from espn_fantasy_basketball_mcp.analysis import blend_season_weight
from espn_fantasy_basketball_mcp.client import ESPNFantasyBasketballClient
from espn_fantasy_basketball_mcp.models import MatchupTeam, PlayerStats, RosterEntry
from espn_fantasy_basketball_mcp.review import (
    TeamDays,
    build_review,
    category_value,
    review_matchup,
)
from tests.fixture_espn import FixtureESPN, fixture_name, use_fixtures

LEAGUE, YEAR, MY_TEAM = 12345, 2027, 8


@pytest.fixture
def espn(monkeypatch) -> FixtureESPN:
    monkeypatch.setenv("ESPN_LEAGUE_ID", str(LEAGUE))
    monkeypatch.setenv("ESPN_YEAR", str(YEAR))
    monkeypatch.setenv("ESPN_TEAM_ID", str(MY_TEAM))
    return use_fixtures(monkeypatch)


@pytest.fixture
def client(espn) -> ESPNFantasyBasketballClient:
    return ESPNFantasyBasketballClient(LEAGUE, YEAR)


def box(period: int, season: int = YEAR, **stats: float) -> dict[str, Any]:
    """One ESPN per-game stat set. Keyword names map to ESPN stat IDs."""
    ids = {"pts": "0", "blk": "1", "stl": "2", "ast": "3", "reb": "6", "to": "11"}
    ids |= {"fgm": "13", "fga": "14", "ftm": "15", "fta": "16", "tpm": "17", "min": "40"}
    raw = {ids[name]: value for name, value in stats.items()}
    raw.setdefault("40", 30.0)
    return {
        "statSplitTypeId": 5,
        "statSourceId": 0,
        "seasonId": season,
        "scoringPeriodId": period,
        "stats": raw,
    }


def add_game_logs(router: FixtureESPN, logs: dict[int, list[dict[str, Any]]]) -> None:
    original = router.load

    def load(name: str) -> Any:
        data = original(name)
        if name == "league_kona_player_info.json":
            for entry in data["players"]:
                entry["player"]["stats"] = entry["player"].get("stats", []) + logs.get(
                    entry["player"]["id"], []
                )
        return data

    router.load = load  # type: ignore[method-assign]


def line(pid: int, **per_game: float) -> PlayerStats:
    return PlayerStats(playerId=pid, playerName=str(pid), timeframe="season", **per_game)


def in_slot(entry: RosterEntry, slot_id: int, name: str) -> RosterEntry:
    return entry.model_copy(update={"lineupSlotId": slot_id, "lineupSlotName": name})


# ------------------------------------------------------------------ 1. the arithmetic
@pytest.mark.asyncio
async def test_review_arithmetic_starters_bench_and_missed_games(client):
    mine = {e.playerId: e for e in (await client.get_team_roster(MY_TEAM)).entries}
    theirs = {e.playerId: e for e in (await client.get_team_roster(3)).entries}
    starter, forward, sub = mine[1001], mine[1002], in_slot(mine[1004], 12, "BENCH")
    center = theirs[2001]
    d1, d2 = date(2026, 10, 26), date(2026, 10, 27)

    def review(score: dict[str, float]):
        return build_review(
            matchup_period=2,
            window=(d1, date(2026, 11, 1)),
            period_dates={7: d1, 8: d2},
            complete=False,
            basis="season",
            # day 2: the sub moves into the lineup after his bench game
            yours=TeamDays(
                8,
                "Us",
                {7: [starter, forward, sub], 8: [starter, forward, in_slot(sub, 11, "UTIL")]},
            ),
            theirs=TeamDays(3, "Them", {7: [center], 8: [center]}),
            logs={
                1001: {
                    7: {
                        "points": 20,
                        "fieldGoalsMade": 8,
                        "fieldGoalsAttempted": 16,
                        "turnovers": 3,
                    },
                    8: {
                        "points": 30,
                        "fieldGoalsMade": 10,
                        "fieldGoalsAttempted": 20,
                        "turnovers": 2,
                    },
                },
                1002: {7: {"points": 10}},  # scheduled both days, sat out day 2
                1004: {7: {"points": 15}},  # played on the bench; no game on day 2
                2001: {
                    7: {
                        "points": 25,
                        "fieldGoalsMade": 10,
                        "fieldGoalsAttempted": 25,
                        "turnovers": 4,
                    },
                    8: {
                        "points": 31,
                        "fieldGoalsMade": 12,
                        "fieldGoalsAttempted": 25,
                        "turnovers": 4,
                    },
                },
            },
            game_dates={1001: {d1, d2}, 1002: {d1, d2}, 1004: {d1}, 2001: {d1, d2}},
            lines={
                1001: line(1001, points=22.0, turnovers=2.5),
                1002: line(1002, points=12.0),
                1004: line(1004, points=9.0),
                2001: line(2001, points=30.0, turnovers=1.0),
            },
            categories=["points", "fieldGoalPercentage", "turnovers"],
            lower_wins={"turnovers"},
            your_side=MatchupTeam(teamId=8, categoryScores=score, scoreSource="final"),
        )

    result = review({"points": 60.0})
    you, opp = result.yourTeam, result.opponentTeam
    # only games in a starting slot count: 20 + 30 + 10, not the sub's 15 on the bench
    assert you.actual["points"] == 60 and opp.actual["points"] == 56
    assert you.expected["points"] == 22 * 2 + 12 * 2 and opp.expected["points"] == 60
    assert (you.gamesScheduled, you.gamesPlayed, you.gamesMissed) == (4, 3, 1)
    assert not you.unreconciled, "box scores add up to ESPN's score"

    by_name = {p.playerId: p for p in you.players}
    assert by_name[1002].gamesMissed == 1 and by_name[1002].pointsVsExpected == 10 - 24
    assert by_name[1001].pointsVsExpected == 50 - 44
    assert by_name[1004].slots == "BENCH x1, UTIL x1"
    assert by_name[1004].benchGamesPlayed == 1 and by_name[1004].benchActual["points"] == 15
    assert by_name[1004].gamesScheduled == 0 and by_name[1004].actual is None

    rows = {r.category: r for r in result.categories}
    points = rows["points"]
    assert (points.actualResult, points.expectedResult, points.asExpected) == ("win", "win", True)
    # 60 - 68 = -8: -12 for the missed game, +4 from the games that were played
    assert (points.yourGamesEffect, points.yourPerformanceEffect) == (-12, 4)
    assert (points.opponentGamesEffect, points.opponentPerformanceEffect) == (0, -4)
    # percentages come from made/attempted, never from averaging
    assert rows["fieldGoalPercentage"].yourActual == 0.5
    assert rows["fieldGoalPercentage"].opponentActual == 0.44
    assert rows["fieldGoalPercentage"].yourGamesEffect is None
    # turnovers: lower wins. 5 against 8 is a win; the lines expected 5 against 2, a loss
    turnovers = rows["turnovers"]
    assert turnovers.lowerIsBetter and turnovers.actualResult == "win"
    assert turnovers.expectedResult == "loss" and turnovers.asExpected is False
    assert (result.actualRecord, result.expectedRecord) == ("3-0-0", "1-1-1")

    notes = " | ".join(result.notes)
    assert "turnovers (expected loss, got win)" in notes
    assert "Your starters missed 1 of 4 scheduled games: Jon Collins (1)" in notes
    assert "bench played games that did not count: Benched Guy (1, 15 points)" in notes
    assert "not finished" in notes

    # ESPN's score disagreeing with the box scores is reported, not hidden
    off = review({"points": 75.0})
    assert off.yourTeam.unreconciled == {"points": 15.0}
    assert "do not add up to ESPN's final matchup score" in " | ".join(off.notes)


def _traded_review(client_roster, played: dict[int, int], through: date | None = None):
    """A starter (1001) in the lineup on days 7, 8 and 9 whose current NBA team plays on days
    7 and 9. `played` maps the scoring periods he has a box score for to his points."""
    d1 = date(2026, 10, 26)
    days = {7: d1, 8: date(2026, 10, 27), 9: date(2026, 10, 28)}
    return build_review(
        matchup_period=2,
        window=(d1, date(2026, 11, 1)),
        period_dates=days,
        complete=True,
        basis="season",
        yours=TeamDays(8, "Us", {p: [client_roster] for p in days}),
        theirs=TeamDays(3, "Them", {p: [] for p in days}),
        logs={1001: {p: {"points": pts} for p, pts in played.items()}},
        game_dates={1001: {days[7], days[9]}},
        lines={1001: line(1001, points=10.0)},
        categories=["points"],
        lower_wins=set(),
        schedule_through=through,
    ).yourTeam


@pytest.mark.asyncio
async def test_a_traded_players_old_games_are_not_added_to_his_new_teams_schedule(client):
    """Live, 2026-12-20: a player traded after the reviewed week showed 7 scheduled games in
    7 days (his new team's 4 plus the 3 he played for his old one) and 4 "missed"."""
    starter = (await client.get_team_roster(MY_TEAM)).entries[0]
    assert starter.playerId == 1001

    # not traded: his team played days 7 and 9 and he sat out day 9
    usual = _traded_review(starter, {7: 20})
    [p] = usual.players
    assert (p.gamesScheduled, p.gamesPlayed, p.gamesMissed) == (2, 1, 1)
    assert p.scheduleNote is None

    # he played day 8, when his current team had no game: he was on another team that day.
    # Day 7 (current team's game, before the trade) is not a game he missed
    traded = _traded_review(starter, {8: 20})
    [p] = traded.players
    assert (p.gamesScheduled, p.gamesPlayed, p.gamesMissed) == (2, 1, 1), (
        "day 8 played, day 9 with his new team missed; day 7 was never his to play"
    )
    assert p.scheduleNote and "another team" in p.scheduleNote
    assert traded.expected["points"] == 20.0, "2 scheduled games x 10, not 3"

    # traded and played for the new team on day 9
    both = _traded_review(starter, {8: 20, 9: 12})
    [p] = both.players
    assert (p.gamesScheduled, p.gamesPlayed, p.gamesMissed) == (2, 2, 0)

    # still with the old team after the window (he plays on day 11, an off day for the
    # current team): none of the current team's games in the window were his
    later = _traded_review(starter, {8: 20, 11: 9}, through=date(2026, 10, 31))
    [p] = later.players
    assert (p.gamesScheduled, p.gamesPlayed, p.gamesMissed) == (1, 1, 0)
    # without schedule knowledge past the window the same log proves nothing
    unseen = _traded_review(starter, {8: 20, 11: 9})
    assert unseen.players[0].gamesScheduled == 2


def test_category_value_handles_empty_percentages():
    assert (
        category_value("freeThrowPercentage", {"freeThrowsMade": 0, "freeThrowsAttempted": 0})
        is None
    )
    assert (
        category_value("freeThrowPercentage", {"freeThrowsMade": 3, "freeThrowsAttempted": 4})
        == 0.75
    )
    assert category_value("points", {}) is None


# ------------------------------------------------------------------ 1. end to end
@pytest.mark.asyncio
async def test_review_matchup_rebuilds_the_week_from_lineups_and_box_scores(client, espn):
    add_game_logs(
        espn,
        {
            1001: [
                box(7, pts=20, fgm=8, fga=16, ftm=2, fta=2, reb=5),
                box(9, pts=30, fgm=11, fga=20, ftm=5, fta=6, reb=4),
                box(3, pts=99),  # before this matchup period
                box(9, season=YEAR - 1, pts=99),  # last season's day 9
                box(10, pts=99, min=0),  # did not play
            ],
            1004: [box(8, pts=15)],  # on the bench all week
            2001: [box(7, pts=10, reb=12)],
        },
    )

    review = await review_matchup(client, MY_TEAM)
    # frozen on the last day of matchup period 2, so that is the week reviewed
    assert review.matchupPeriod == 2 and review.window == ["2026-10-26", "2026-11-01"]
    assert review.daysReviewed[0] == "2026-10-26" and len(review.daysReviewed) == 7
    assert review.complete is False and review.basis == "blend"

    you, opp = review.yourTeam, review.opponentTeam
    assert (you.teamId, opp.teamId) == (MY_TEAM, 3)
    assert you.actual["points"] == 50 and you.actual["rebounds"] == 9
    assert opp.actual["points"] == 10 and opp.actual["rebounds"] == 12
    guard = next(p for p in you.players if p.playerId == 1001)
    assert guard.gamesPlayed == 2 and guard.gamesScheduled >= 2
    assert guard.gamesMissed == guard.gamesScheduled - 2
    assert guard.actual["fieldGoalsAttempted"] == 36 and guard.slots == "PG x7"
    benched = next(p for p in you.players if p.playerId == 1004)
    assert benched.benchGamesPlayed == 1 and benched.benchActual["points"] == 15

    # the fixture's ESPN score was not built from these box scores: the gap is reported
    assert you.scoreSource == "final" and you.scoreReported["points"] != 50
    assert you.unreconciled["points"] == you.scoreReported["points"] - 50

    # for every counting category the two effects account for the whole miss
    for row in review.categories:
        if row.yourGamesEffect is None:
            continue
        assert row.yourActual - row.yourExpected == pytest.approx(
            row.yourGamesEffect + row.yourPerformanceEffect, abs=0.25
        )
    assert {r.category for r in review.categories} >= {"points", "rebounds", "fieldGoalPercentage"}

    # one roster request per day per team, each for an explicit scoring period (7..13)
    days = [p["scoringPeriodId"] for _, p, _ in espn.requests_for("league_mRoster.json") if p]
    assert sorted({int(d) for d in days}) == list(range(7, 14))


@pytest.mark.asyncio
async def test_review_matchup_tool_and_its_refusals(client, espn):
    result = await review_matchup_tool(matchup_period=1, basis="season")
    assert result["matchupPeriod"] == 1 and result["complete"] is True
    assert result["basis"] == "season" and "TODAY's" in result["method"]
    assert {"yourTeam", "opponentTeam", "categories", "notes", "actualRecord"} <= set(result)

    with pytest.raises(ValueError, match="has not been played"):
        await review_matchup(client, MY_TEAM, 3)
    with pytest.raises(ValueError, match="Invalid basis"):
        await review_matchup(client, MY_TEAM, 2, basis="vibes")


@pytest.mark.asyncio
async def test_period_logs_are_keyed_by_day_for_this_season_only(client, espn):
    add_game_logs(espn, {1001: [box(7, pts=20), box(7, season=YEAR - 1, pts=5), box(8, min=0)]})
    logs = await client.get_player_period_logs([1001, 1002], 10)
    assert list(logs[1001]) == [7] and logs[1001][7]["points"] == 20
    assert logs[1002] == {}, "a player with no games still has an entry"
    assert await client.get_player_period_logs([], 10) == {}


# ------------------------------------------------------------------ 2. transactions
def transaction_days(router: FixtureESPN) -> list[str | None]:
    return [
        (params or {}).get("scoringPeriodId")
        for _, params, _ in router.requests_for("league_mTransactions.json")
    ]


@pytest.mark.asyncio
async def test_transactions_search_a_window_of_days_not_just_today(client, espn):
    # ESPN is on scoring period 13 and charges moves made now to period 14
    periods = await client.transaction_periods()
    assert list(periods) == list(range(1, 15)), "14 days back, clipped to opening night"
    assert list(await client.transaction_periods(3)) == [11, 12, 13, 14]

    transactions = await client.get_transactions(limit=200)
    assert sorted(transaction_days(espn), key=int) == [str(p) for p in periods]
    ids = [t.id for t in transactions]
    assert len(ids) == len(set(ids)) == 3, "the same move seen on several days is listed once"

    espn.requests.clear()
    await client.get_transactions(scoring_period=12)
    assert transaction_days(espn) == ["12"], "an explicit day is still one request"

    for bad in (0, 61, True):
        with pytest.raises(ValueError, match="Invalid days"):
            await client.transaction_periods(bad)


@pytest.mark.asyncio
async def test_transactions_tool_says_what_it_searched(espn):
    result = await get_transactions_tool(days=3)
    assert result["periodsSearched"].startswith("scoring periods 11-14 (the last 3 days")
    assert result["count"] == len(result["transactions"])

    one_day = await get_transactions_tool(scoring_period=12)
    assert one_day["periodsSearched"] == "scoring period 12 only"

    capped = await get_transactions_tool(limit=1)
    assert capped["count"] == 1 and "stopped at limit=1" in capped["periodsSearched"]


@pytest.mark.asyncio
async def test_one_failed_day_does_not_hide_the_rest(client, espn, monkeypatch):
    inner = ESPNFantasyBasketballClient._make_request

    def failing(days: set[str] | None):
        async def request(self, url, params=None, headers=None):
            is_log = fixture_name(url, params, headers) == "league_mTransactions.json"
            day = (params or {}).get("scoringPeriodId")
            if is_log and (days is None or day in days):
                raise httpx.HTTPError(f"day {day} unavailable")
            return await inner(self, url, params, headers)

        return request

    monkeypatch.setattr(ESPNFantasyBasketballClient, "_make_request", failing({"12"}))
    assert len(await client.get_transactions(limit=200)) == 3

    monkeypatch.setattr(ESPNFantasyBasketballClient, "_make_request", failing(None))
    with pytest.raises(httpx.HTTPError):
        await client.get_transactions()
    with pytest.raises(httpx.HTTPError):
        await client.get_transactions(scoring_period=12)


# ------------------------------------------------------------------ 3. default basis
def test_blend_weight_grows_with_the_sample():
    assert [blend_season_weight(g) for g in (None, 0, 1, 5, 10, 60)] == [0, 0, 0.05, 0.25, 0.5, 0.5]
    assert blend_season_weight(-3) == 0


@pytest.mark.asyncio
async def test_tools_default_to_the_blend(espn):
    default = await analyze_matchup_tool(matchup_period=3)
    assert default["basis"] == "blend" and "equal weight" in default["basisDescription"]
    assert default["alternateBasis"] == "season"
    explicit = await analyze_matchup_tool(matchup_period=3, basis="projections")
    assert explicit["basis"] == "projections"
