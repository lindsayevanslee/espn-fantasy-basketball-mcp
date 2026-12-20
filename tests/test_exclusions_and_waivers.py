"""Regression tests for the live feedback of 20 December 2026.

1. The optimizer could not leave a player out, so there was no tool-verified lineup without
   a player the user did not expect to play: `optimize_lineup(exclude_ids=[...])`.
2. Streamer results did not say whether a player was a free agent or on waivers:
   each option carries availabilityStatus / waiverProcessDateISO / availabilityNote, the
   notes name the players who are claims, and a waiver player's games before his claim
   processes are not counted.

(The third report, a return date with "no timetable" counted as a real return, is covered in
tests/test_return_date_types.py.)

Nothing here touches the network (conftest.py blocks it).
"""

from __future__ import annotations

import pytest

import espn_fantasy_basketball as server
from espn_fantasy_basketball_mcp.client import ESPNFantasyBasketballClient
from tests.fixture_espn import use_fixtures
from tests.test_feedback_round3 import LEAGUE, MY_TEAM, YEAR, _all_guards, _optimizer_patches
from tests.test_lineup_feedback import _weekly_fixture
from tests.test_matchup_analysis import CURRENT_PERIOD, _day, _entry
from tests.test_streamers_and_scenarios import _rank

# Hand arithmetic here is in whole games; tests/test_game_played_rate.py covers the real rate
pytestmark = pytest.mark.usefixtures("every_game_played")

NEXT = CURRENT_PERIOD + 1


# ------------------------------------------------------------------ 1. optimizer exclusions
async def _optimize(monkeypatch, period: int = NEXT, healthy: bool = True, lock=None, **kwargs):
    """optimize_lineup on a three-guard roster with two starting slots (PG, SG).

    101 starts at PG, 102 at SG, 103 sits; everyone has two games at 10 points. With
    `healthy` False, 102 is listed OUT as in the shared fixture. `lock` is a player ID whose
    slot ESPN has locked.
    """
    monkeypatch.setenv("MY_TIMEZONE", "UTC")
    client = ESPNFantasyBasketballClient(league_id=LEAGUE, year=YEAR)
    settings, matchup, schedules = _weekly_fixture("FIRSTGAME_WEEKLY", period)
    settings.rosterSettings.lineupSlotCounts = {"0": 1, "1": 1, "12": 3, "13": 1}
    entries = matchup.yourRoster.entries
    if healthy:
        entries[1] = _entry(102, slot=1)
    for i, e in enumerate(entries):
        entries[i] = e.model_copy(update={"lineupLocked": e.playerId == lock})
    _all_guards(matchup)
    p = _optimizer_patches(client, settings, matchup, schedules)
    with p[0], p[1], p[2], p[3], p[4]:
        return await client.optimize_lineup(1, period, **kwargs)


@pytest.mark.asyncio
async def test_excluded_starter_is_benched_in_every_option(monkeypatch):
    """Live report: no way to ask for the best lineup without Knueppel, whom the projection
    counted as playing."""
    free = await _optimize(monkeypatch, top=5)
    assert free.lineupsEvaluated == 3 and free.excludedPlayers == []
    assert any("Player 102" in o.lineup.values() for o in free.options)

    result = await _optimize(monkeypatch, top=5, exclude_ids=[102])
    assert result.excludedPlayers == ["Player 102 (102)"]
    assert result.lineupsEvaluated == 1, "101 + 103 is the only lineup without him"
    for o in result.options:
        assert "Player 102" not in o.lineup.values() and "Player 102" in o.bench
    best = result.options[0]
    assert best.lineup == {"PG": "Player 101", "SG": "Player 103"}
    assert best.changes == ["start Player 103 (2 games)", "sit Player 102 (2 games)"]
    assert result.currentLineup["SG"] == "Player 102" and result.currentIsBest is False, (
        "the current lineup starts the excluded player, so it cannot be the answer"
    )
    assert any(
        n.startswith("The current lineup starts Player 102, excluded by exclude_ids")
        and "best lineup without him" in n
        for n in result.notes
    )
    assert "Excluded from starting slots (exclude_ids): Player 102 (102)" in result.notes


@pytest.mark.asyncio
async def test_excluding_a_bench_player_leaves_the_current_lineup_eligible(monkeypatch):
    result = await _optimize(monkeypatch, exclude_ids=[103])
    assert result.lineupsEvaluated == 1 and result.currentIsBest is True
    assert result.options[0].isCurrent and result.options[0].bench == ["Player 103"]


@pytest.mark.asyncio
async def test_excluded_player_does_not_fill_an_empty_slot(monkeypatch):
    """A player with no games is started only to avoid an empty slot; an excluded one is not
    started even then."""
    out = await _optimize(monkeypatch, healthy=False, exclude_ids=[103])
    assert out.options[0].lineup == {"PG": "Player 101", "SG": "Player 102"}, (
        "102 (OUT) fills SG because 103 is excluded"
    )
    short = await _optimize(monkeypatch, healthy=False, exclude_ids=[102, 103])
    assert short.options[0].lineup == {"PG": "Player 101"}
    assert sorted(short.options[0].bench) == ["Player 102", "Player 103"]
    assert any(n.startswith("Not enough eligible players") for n in short.notes)
    assert not any(n.startswith("Not enough eligible players") for n in out.notes)


@pytest.mark.asyncio
async def test_excluded_player_in_a_locked_slot_stays_and_is_called_out(monkeypatch):
    result = await _optimize(monkeypatch, period=CURRENT_PERIOD, lock=102, exclude_ids=[102])
    assert result.fixedPlayers == ["Player 102 (SG, locked)"]
    assert all(o.lineup["SG"] == "Player 102" for o in result.options)
    assert any(
        n == "Excluded but locked into a starting slot for this period, so he stays: "
        "Player 102 (SG)"
        for n in result.notes
    )


@pytest.mark.asyncio
async def test_exclusions_are_validated(monkeypatch):
    with pytest.raises(ValueError, match=r"not on it: \[999\]"):
        await _optimize(monkeypatch, exclude_ids=[999])
    with pytest.raises(ValueError, match="exclude_id"):
        await _optimize(monkeypatch, exclude_ids=[-1])
    with pytest.raises(ValueError, match="Invalid player ID"):
        await server.optimize_lineup(team_id=1, league_id=LEAGUE, exclude_ids=["Knueppel"])


@pytest.mark.asyncio
async def test_optimize_lineup_tool_accepts_exclusions_end_to_end(monkeypatch):
    monkeypatch.setenv("ESPN_LEAGUE_ID", str(LEAGUE))
    monkeypatch.setenv("ESPN_YEAR", str(YEAR))
    monkeypatch.setenv("ESPN_TEAM_ID", str(MY_TEAM))
    use_fixtures(monkeypatch)
    # MCP clients may send IDs as strings
    result = await server.optimize_lineup(matchup_period=3, exclude_ids=["1004"])
    assert result["excludedPlayers"] == ["Benched Guy (1004)"]
    # the fixture league locks daily, where the lineup does not change the projection
    assert any(
        n.startswith("exclude_ids has no effect in a daily-lock league") for n in result["notes"]
    )


# ------------------------------------------------------------------ 2. free agent or waivers
@pytest.mark.asyncio
async def test_streamer_options_say_free_agent_or_waivers(monkeypatch):
    """Live report: the ranking did not say which options could be added now and which were
    waiver claims."""
    process = f"{_day(-1)}T03:00:00-05:00"  # already processed-by date: costs no games
    ranking, _ = await _rank(
        monkeypatch,
        pool={
            301: {
                "availabilityStatus": "FREEAGENT",
                "availabilityNote": "Free agent: can be added now",
            },
            302: {
                "availabilityStatus": "WAIVERS",
                "waiverProcessDateISO": process,
                "availabilityNote": f"On waivers; claims process {process}",
            },
        },
    )
    by_id = {o.playerId: o for o in ranking.options}
    assert by_id[301].availabilityStatus == "FREEAGENT"
    assert by_id[301].availabilityNote == "Free agent: can be added now"
    assert by_id[301].waiverProcessDateISO is None
    assert by_id[302].availabilityStatus == "WAIVERS"
    assert by_id[302].waiverProcessDateISO == process
    assert by_id[302].availabilityNote == f"On waivers; claims process {process}"
    assert by_id[302].gamesInProjection == 3, "the claim processes before his first game"
    waiver_notes = [n for n in ranking.notes if n.startswith("On waivers, so the add is a claim")]
    assert len(waiver_notes) == 1
    assert "Player 302" in waiver_notes[0] and "Player 301" not in waiver_notes[0]
    # 303 came back from ESPN without a pool status: say so instead of implying he is free
    assert by_id[303].availabilityStatus is None
    assert any(
        n.startswith("ESPN did not say whether these are free agents or on waivers")
        and "Player 303" in n
        for n in ranking.notes
    )


@pytest.mark.asyncio
async def test_waiver_player_cannot_score_before_his_claim_processes(monkeypatch):
    """Games are on days 1, 2 and 3. A claim that processes on day 2 misses the first."""
    process = f"{_day(2)}T03:00:00-05:00"
    waiting = {
        "availabilityStatus": "WAIVERS",
        "waiverProcessDateISO": process,
        "availabilityNote": f"On waivers; claims process {process}",
    }
    free, _ = await _rank(monkeypatch)
    ranking, _ = await _rank(monkeypatch, pool={301: waiting})
    before = next(o for o in free.options if o.playerId == 301)
    after = next(o for o in ranking.options if o.playerId == 301)
    assert before.gamesInProjection == 3 and after.gamesInProjection == 2
    assert after.expectedCategoryWinsDelta <= before.expectedCategoryWinsDelta
    assert after.availabilityNote == (
        f"On waivers; claims process {process}; 1 game(s) before the claim processes are "
        "not counted"
    )


@pytest.mark.asyncio
async def test_player_on_another_team_is_labelled(monkeypatch):
    ranking, _ = await _rank(
        monkeypatch, candidate_ids=[301], pool={301: {"availabilityStatus": "ONTEAM"}}
    )
    assert ranking.options[0].availabilityStatus == "ONTEAM"
    assert ranking.options[0].availabilityNote == "On another fantasy team: not available to add"


@pytest.mark.asyncio
async def test_rank_streamers_tool_reports_pool_status_on_fixtures(monkeypatch):
    monkeypatch.setenv("ESPN_LEAGUE_ID", str(LEAGUE))
    monkeypatch.setenv("ESPN_YEAR", str(YEAR))
    monkeypatch.setenv("ESPN_TEAM_ID", str(MY_TEAM))
    monkeypatch.delenv("ESPN_S2", raising=False)
    monkeypatch.delenv("ESPN_SWID", raising=False)
    use_fixtures(monkeypatch)
    result = await server.rank_streamers(drop_id=1004, matchup_period=3)
    status = {o["playerId"]: o for o in result["options"]}
    assert status[7001]["availabilityStatus"] == "FREEAGENT"
    assert status[7001]["availabilityNote"] == "Free agent: can be added now"
    assert status[7003]["availabilityStatus"] == "WAIVERS"
    assert status[7003]["waiverProcessDateISO"].startswith("2026-11-03")
    assert any(
        n.startswith("On waivers, so the add is a claim") and status[7003]["playerName"] in n
        for n in result["notes"]
    )
