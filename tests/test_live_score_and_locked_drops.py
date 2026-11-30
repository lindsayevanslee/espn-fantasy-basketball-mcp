"""Regressions from the 2026-11-29 matchup, where the projection and the "current" score were
both wrong on the last evening of the week:

1. ESPN's ``cumulativeScore`` takes a day's games only once that scoring period is final. At
   21:40 CT the tools reported a 1-7 score that left out every game played that day (8
   player-games on one side, 5 on the other) while also counting zero games remaining, so the
   day's games were in neither bucket. The live totals are in ``cumulativeScoreLive``.
2. The opponent had dropped a UTIL starter mid-week. Under a weekly lock he stays in the locked
   lineup and his games count for that team until the week ends, but he was removed from the
   roster as a "stale entry", so the opponent was projected a starter short.
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from espn_fantasy_basketball import analyze_matchup as analyze_matchup_tool
from espn_fantasy_basketball import get_matchups as get_matchups_tool
from espn_fantasy_basketball import get_my_current_matchup as get_my_current_matchup_tool
from espn_fantasy_basketball_mcp.analysis import (
    compute_analysis,
    gather_inputs,
    score_source,
    unscored_day,
)
from espn_fantasy_basketball_mcp.client import ESPNFantasyBasketballClient
from espn_fantasy_basketball_mcp.dates import remaining_game_dates_by_player
from espn_fantasy_basketball_mcp.models import PlayerSchedule, RosterScheduleSummary
from tests.fixture_espn import FixtureESPN, use_fixtures

LEAGUE, YEAR, MY_TEAM = 12345, 2027, 8
ET = ZoneInfo("America/New_York")
# 23:30 on the frozen day: every game of the day has tipped off
LATE = datetime(2026, 11, 1, 23, 30, tzinfo=ET)


@pytest.fixture
def espn(monkeypatch) -> FixtureESPN:
    monkeypatch.setenv("ESPN_LEAGUE_ID", str(LEAGUE))
    monkeypatch.setenv("ESPN_YEAR", str(YEAR))
    monkeypatch.setenv("ESPN_TEAM_ID", str(MY_TEAM))
    return use_fixtures(monkeypatch)


@pytest.fixture
def client(espn) -> ESPNFantasyBasketballClient:
    return ESPNFantasyBasketballClient(LEAGUE, YEAR)


def patch_fixture(router: FixtureESPN, name: str, mutate: Any) -> None:
    """Apply ``mutate`` to one fixture every time it is served."""
    original = router.load

    def load(requested: str) -> Any:
        data = original(requested)
        if requested == name:
            mutate(data)
        return data

    router.load = load  # type: ignore[method-assign]


def add_live_scores(points_added: dict[int, float]) -> Any:
    """Give the current matchup (period 2) a cumulativeScoreLive ahead of the final score."""

    def mutate(data: dict[str, Any]) -> None:
        for item in data["schedule"]:
            if item["matchupPeriodId"] != 2:
                continue
            for side in (item["home"], item["away"]):
                final = side["cumulativeScore"]
                live = {
                    "wins": 5,
                    "losses": 3,
                    "ties": 0,
                    "scoreByStat": {k: dict(v) for k, v in final["scoreByStat"].items()},
                }
                live["scoreByStat"]["0"]["score"] += points_added.get(side["teamId"], 0)
                side["cumulativeScoreLive"] = live

    return mutate


def schedule(*games: tuple[str, str | None]) -> RosterScheduleSummary:
    return RosterScheduleSummary(
        teamId=1,
        scoringPeriod=2,
        playerSchedules=[
            PlayerSchedule.model_validate(
                {
                    "playerId": 1,
                    "playerName": "Test Player",
                    "teamAbbreviation": "NYK",
                    "games": [
                        {"date": day, "opponent": "BOS", "is_home": True, "datetimeISO": tip}
                        for day, tip in games
                    ],
                    "gamesThisWeek": len(games),
                    "gamesNextWeek": 0,
                }
            )
        ],
        totalGamesThisWeek=len(games),
        totalGamesNextWeek=0,
        averageGamesPerPlayer=float(len(games)),
    )


# ------------------------------------------------------------------ 1. which games remain
def test_started_games_remain_while_the_score_excludes_their_day():
    games = schedule(
        ("2026-10-31", "2026-10-31T19:00:00-04:00"),  # yesterday: in every score
        ("2026-11-01", "2026-11-01T15:00:00-04:00"),  # today, finished hours ago
        ("2026-11-01", "2026-11-01T22:30:00-04:00"),  # today, in progress
        ("2026-11-02", "2026-11-02T19:00:00-05:00"),  # next matchup period
    )
    window_end = date(2026, 11, 1)

    # live score: both of today's games are in it, nothing is left
    assert remaining_game_dates_by_player(games, LATE, window_end) == {1: []}
    # end-of-day score: today's games are in neither the score nor "played", so they remain
    assert remaining_game_dates_by_player(games, LATE, window_end, date(2026, 11, 1)) == {
        1: [date(2026, 11, 1), date(2026, 11, 1)]
    }
    # the window still bounds it, and an earlier day is never brought back
    assert remaining_game_dates_by_player(games, LATE, date(2026, 10, 31), date(2026, 11, 1)) == {
        1: []
    }


# ------------------------------------------------------------------ 2. reading the score
def test_live_score_is_preferred_over_the_end_of_day_score():
    final = {"wins": 1, "losses": 7, "scoreByStat": {"0": {"score": 326.0}}}
    live = {"wins": 3, "losses": 5, "scoreByStat": {"0": {"score": 441.0}}}
    pick = ESPNFantasyBasketballClient._matchup_score

    assert pick({"cumulativeScore": final, "cumulativeScoreLive": live}) == (live, "live")
    assert pick({"cumulativeScore": final}) == (final, "final")
    # a past or future matchup carries an empty live block: fall back, never report zeros
    assert pick({"cumulativeScore": final, "cumulativeScoreLive": {"scoreByStat": {}}}) == (
        final,
        "final",
    )
    assert pick({"cumulativeScore": final, "cumulativeScoreLive": None}) == (final, "final")
    assert pick({}) == ({}, "final")


@pytest.mark.asyncio
async def test_matchup_tools_ask_for_and_report_the_live_score(espn):
    patch_fixture(espn, "league_mMatchup.json", add_live_scores({8: 115.0, 3: 80.0}))

    result = await get_matchups_tool()
    views = [params["view"] for _, params, _ in espn.requests_for("league_mMatchup.json")]
    assert ["mMatchup", "mMatchupScore"] in views, "the live score lives in mMatchupScore"

    matchup = result["matchups"][0]
    sides = {side["teamId"]: side for side in (matchup["home"], matchup["away"])}
    assert sides[8]["scoreSource"] == sides[3]["scoreSource"] == "live"
    assert sides[3]["categoryScores"]["points"] == 580 + 80.0
    assert (sides[8]["categoryWins"], sides[8]["categoryLosses"]) == (5, 3)
    assert "live totals" in matchup["scoreNote"]

    current = await get_my_current_matchup_tool()
    current = current.get("result", current)
    assert current["yourTeam"]["scoreSource"] == "live"
    assert "live totals" in current["scoreNote"]


@pytest.mark.asyncio
async def test_end_of_day_score_is_labelled_as_missing_today(espn):
    result = await get_matchups_tool()
    matchup = result["matchups"][0]
    assert matchup["home"]["scoreSource"] == matchup["away"]["scoreSource"] == "final"
    assert "EXCLUDE every game played on 2026-11-01" in matchup["scoreNote"]

    # a finished week has nothing in flight, so it gets no warning
    past = await get_matchups_tool(matchup_period=1)
    assert all("scoreNote" not in m for m in past["matchups"])


# ------------------------------------------------------------------ 3. the projection
@pytest.mark.asyncio
async def test_todays_games_are_projected_when_the_score_excludes_them(client, espn):
    final_inputs = dataclasses.replace(await gather_inputs(client, MY_TEAM, 2), now=LATE)
    assert score_source(final_inputs) == "final"
    assert unscored_day(final_inputs) == date(2026, 11, 1)
    final = compute_analysis(final_inputs)

    ESPNFantasyBasketballClient.clear_cache()
    patch_fixture(espn, "league_mMatchup.json", add_live_scores({}))
    live_inputs = dataclasses.replace(await gather_inputs(client, MY_TEAM, 2), now=LATE)
    assert score_source(live_inputs) == "live" and unscored_day(live_inputs) is None
    live = compute_analysis(live_inputs)

    # Late on the last day every game has tipped off. With the live score they are all in
    # the score; with the end-of-day score they are in neither bucket unless projected.
    assert live.yourGamesRemaining == 0 and live.opponentGamesRemaining == 0
    assert final.yourGamesRemaining > 0, "the fixture has games on 2026-11-01"
    assert final.scoreSource == "final" and live.scoreSource == "live"
    assert "exclude every game played on 2026-11-01" in (final.scoreNote or "")
    assert f"The {final.yourGamesRemaining} game(s) your roster" in (final.scoreNote or "")
    assert "live totals" in (live.scoreNote or "")

    points = {c.category: c for c in final.categoryProjections}["points"]
    assert points.yourProjected > points.yourCurrent, "today's games are added to the total"


@pytest.mark.asyncio
async def test_next_weeks_projection_has_no_unscored_day(client):
    inputs = await gather_inputs(client, MY_TEAM, 3)
    assert unscored_day(inputs) is None
    assert compute_analysis(inputs).scoreNote is None


@pytest.mark.asyncio
async def test_analyze_matchup_tool_carries_the_score_note(espn):
    result = await analyze_matchup_tool(matchup_period=2)
    assert result["scoreSource"] == "final"
    assert "2026-11-01" in result["scoreNote"]


# ------------------------------------------------------------------ 4. dropped but locked in
def weekly_lock(data: dict[str, Any]) -> None:
    data["settings"]["rosterSettings"]["lineupLocktimeType"] = "INDIVIDUAL_FIRSTGAME_WEEKLY"


@pytest.mark.asyncio
async def test_dropped_starter_keeps_scoring_under_a_weekly_lock(client, espn):
    patch_fixture(espn, "league_mSettings.json", weekly_lock)

    roster = await client.get_team_roster(12)
    by_name = {e.playerPoolEntry.player.fullName: e for e in roster.entries}
    # Stale Center was dropped (onTeamId=0) but sits in the locked C slot: still this team's
    assert set(by_name) == {"Stale Center", "Loyal Forward", "Solid Wing"}
    assert by_name["Stale Center"].droppedStillInLineup is True
    assert by_name["Loyal Forward"].droppedStillInLineup is None
    assert roster.droppedStillInLineup == ["Stale Center (onTeamId=0)"]
    # Traded Guard was on the bench: he scores nothing either way and is still removed
    assert roster.staleEntriesRemoved == ["Traded Guard (onTeamId=5)"]

    # the flag survives the slim roster the matchup tools return
    slim = client._make_roster_slim(roster)
    assert [e.droppedStillInLineup for e in slim.entries].count(True) == 1


@pytest.mark.asyncio
async def test_dropped_starter_is_gone_from_next_weeks_roster(client, espn):
    patch_fixture(espn, "league_mSettings.json", weekly_lock)

    # scoring period 14 is 2026-11-02, the first day of the next matchup period
    roster = await client.get_team_roster(12, scoring_period=14)
    names = {e.playerPoolEntry.player.fullName for e in roster.entries}
    assert names == {"Loyal Forward", "Solid Wing"}
    assert roster.droppedStillInLineup is None

    # and a planned lineup for a later day never inherits him from today's roster
    today = await client.get_team_roster(12)
    merged = client._with_planned_lineup(today, roster)
    assert "Stale Center" not in {e.playerPoolEntry.player.fullName for e in merged.entries}


@pytest.mark.asyncio
async def test_daily_lock_still_removes_dropped_players(client):
    roster = await client.get_team_roster(12)
    assert [e.playerPoolEntry.player.fullName for e in roster.entries] == [
        "Loyal Forward",
        "Solid Wing",
    ]
    assert roster.droppedStillInLineup is None


@pytest.mark.asyncio
async def test_projection_names_the_dropped_starter_it_still_counts(client, espn):
    patch_fixture(espn, "league_mSettings.json", weekly_lock)
    inputs = await gather_inputs(client, MY_TEAM, 2)
    dropped_side = (await client.get_team_roster(12)).entries
    analysis = compute_analysis(dataclasses.replace(inputs, opponent_entries=dropped_side))

    flagged = [p.playerName for p in analysis.opponentPlayers if p.droppedStillInLineup]
    assert flagged == ["Stale Center"]
    note = next(n for n in analysis.strategyNotes if "still locked into this week's lineup" in n)
    assert note.startswith("The opponent's dropped player(s)") and "Stale Center" in note
