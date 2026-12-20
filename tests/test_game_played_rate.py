"""A scheduled game is not a played game (backtest finding, 20 December 2026).

Replayed over seven finished weeks of real box scores, the per-game numbers were right but
players who were started and not ruled out played only about nine in ten of their teams'
games, so every projected total ran high and the ranges were too narrow: a stated 85% came
true 78% of the time. The tools now count such a game as GAME_PLAYED_RATE of a game and
carry the uncertainty, including missed games coming in runs, into the spread.

Most other test modules ask for the `every_game_played` fixture so their hand arithmetic can
stay in whole games. This module is where the real rate is pinned. Nothing here touches the
network.
"""

from __future__ import annotations

import inspect
from datetime import date, timedelta

import pytest

from espn_fantasy_basketball_mcp import outcomes
from espn_fantasy_basketball_mcp.analysis import expected_games_for, projection_method
from espn_fantasy_basketball_mcp.backtest import Engine, run_backtest
from espn_fantasy_basketball_mcp.constants import GAME_PLAYED_RATE
from espn_fantasy_basketball_mcp.outcomes import (
    LEAGUE_DISPERSION,
    ShootingLoad,
    percentage_variance,
    total_variance,
)
from tests.test_lineup_feedback import _out
from tests.test_matchup_analysis import TODAY, _day, _entry
from tests.test_outcome_range import _analyze, _category, _points_matchup

BENCH, IR = 12, 13
END = TODAY + timedelta(days=6)


def _dates(*offsets: int) -> list[date]:
    return [TODAY + timedelta(days=o) for o in offsets]


def _games(entry, offsets=(1, 2, 3, 4), weekly_lock=False, **kwargs):
    return expected_games_for(entry, _dates(*offsets), END, TODAY, weekly_lock, **kwargs)


# ------------------------------------------------------------------- the rate itself
def test_the_rate_is_the_measured_one_and_the_backtest_defaults_to_it():
    # Measured at 0.89 to 0.91 on hypothetical teams and 0.94 for one league's starters. A
    # change to this number should come with a backtest run, not a guess: see the README.
    assert GAME_PLAYED_RATE == 0.92
    assert inspect.signature(run_backtest).parameters["games_factor"].default == GAME_PLAYED_RATE
    assert inspect.signature(Engine).parameters["games_factor"].default == GAME_PLAYED_RATE


def test_a_healthy_players_four_games_count_as_fewer_than_four():
    g = _games(_entry(101))
    assert g.scheduled == 4, "the schedule itself is not discounted"
    assert g.playable == g.counted == pytest.approx(4 * 0.92)
    assert g.probability == 0.92
    assert g.note is None, "an ordinary player gets no note: the method text explains the rate"


@pytest.mark.parametrize("status", ["ACTIVE", "DAY_TO_DAY", "QUESTIONABLE", None])
def test_every_status_that_is_not_ruled_out_gets_the_same_rate(status):
    assert _games(_entry(101, injury=status)).counted == pytest.approx(4 * 0.92)


def test_a_doubtful_player_is_half_of_that():
    g = _games(_entry(101, injury="DOUBTFUL"), offsets=(1, 2))
    assert g.counted == pytest.approx(2 * 0.5 * 0.92)
    assert g.probability == pytest.approx(0.46), "each game is played with this chance"


def test_a_ruled_out_player_still_counts_nothing():
    g = _games(_entry(101, injury="OUT"))
    assert (g.scheduled, g.playable, g.counted) == (4, 0.0, 0.0)
    assert g.probability == 1.0, "nothing is counted, so nothing is uncertain"


def test_a_returning_players_games_from_his_date_are_discounted_too():
    g = _games(_out(101, 0, _day(3)))
    assert g.playable == pytest.approx(2 * 0.92), "days 3 and 4 of 1, 2, 3, 4"
    assert g.probability == 0.92
    assert "2 of 4 game(s) on or after it count" in (g.note or "")


def test_the_what_if_return_uses_the_same_rate():
    g = _games(_out(101, 0, _day(3), return_type="placeholder"), assume_return=True)
    assert g.playable == pytest.approx(2 * 0.92)


def test_a_simulated_absence_removes_whole_games_before_the_rate():
    g = _games(_entry(101), absence=1)
    assert g.scheduled == 4 and g.counted == pytest.approx(3 * 0.92)


def test_slots_that_do_not_score_still_count_nothing():
    bench = _games(_entry(101, slot=BENCH), weekly_lock=True)
    assert bench.playable == pytest.approx(4 * 0.92) and bench.counted == 0.0
    assert _games(_entry(101, slot=BENCH), weekly_lock=False).counted == pytest.approx(4 * 0.92)
    assert _games(_entry(101, slot=IR)).counted == 0.0


# ----------------------------------------------------------------------- the spread
def test_uncertain_games_by_hand():
    # 20 a game, dispersion 2 -> one game's variance 40. Four scheduled games at 0.92 each,
    # from a 30-game sample:
    #   noise in the games played      4 x 0.92 x 40                   = 147.2
    #   games missed one by one        4 x 0.92 x 0.08 x 20^2          = 117.76
    #   games missed all together      0.92 x 0.08 x (4 x 20)^2        = 471.04
    #   the mix                        0.7 x 117.76 + 0.3 x 471.04     = 223.744
    #   error in the average           3.68^2 x 40 / 30                = 18.0565
    assert outcomes.MISSED_GAMES_TOGETHER == 0.3
    assert total_variance(20.0, 2.0, 3.68, 0.92, 30.0) == pytest.approx(
        147.2 + 223.744 + 3.68**2 * 40 / 30
    )


def test_a_game_that_might_be_missed_is_wider_than_the_same_expectation_played_for_sure():
    uncertain = total_variance(20.0, 2.0, 3.68, 0.92, 30.0)
    certain = total_variance(20.0, 2.0, 3.68, 1.0, 30.0)
    assert uncertain > 1.5 * certain


def test_games_missed_in_runs_are_wider_than_games_missed_one_by_one(monkeypatch):
    spread = {}
    for together in (0.0, 0.3, 1.0):
        monkeypatch.setattr(outcomes, "MISSED_GAMES_TOGETHER", together)
        spread[together] = total_variance(20.0, 2.0, 3.68, 0.92, 30.0)
    average_error = 3.68**2 * 40 / 30
    assert spread[0.0] == pytest.approx(147.2 + 117.76 + average_error), "independent coin flips"
    assert spread[1.0] == pytest.approx(147.2 + 471.04 + average_error), "all or nothing"
    assert spread[0.0] < spread[0.3] < spread[1.0]


def test_one_scheduled_game_cannot_be_missed_in_a_run(monkeypatch):
    # with a single game "one by one" and "all together" are the same thing
    values = set()
    for together in (0.0, 1.0):
        monkeypatch.setattr(outcomes, "MISSED_GAMES_TOGETHER", together)
        values.add(round(total_variance(20.0, 2.0, 0.92, 0.92, 30.0), 9))
    assert len(values) == 1


# --------------------------------------------------------------- through the analysis
@pytest.mark.asyncio
async def test_the_matchup_projection_counts_and_spreads_the_discounted_games(monkeypatch):
    games = [_day(1), _day(2), _day(3)]
    analysis = await _analyze(monkeypatch, **_points_matchup(games, lead=10.0))
    points = _category(analysis, "points")
    assert points.yourProjected == pytest.approx(310.0 + 20.0 * 3 * 0.92)
    assert points.opponentProjected == pytest.approx(300.0 + 20.0 * 3 * 0.92)
    assert points.projectedLead == pytest.approx(10.0), "both sides are discounted alike"
    assert analysis.yourGamesRemaining == 3 and analysis.yourExpectedGames == 2.76
    [mine] = analysis.playerRecommendations
    assert (mine.gamesRemaining, mine.expectedGames, mine.gamesInProjection) == (3, 2.76, 2.76)
    assert mine.projectedTotals["points"] == pytest.approx(20.0 * 2.76)
    # the lead's spread is the two players' variances, each with the games uncertain
    one_side = total_variance(20.0, LEAGUE_DISPERSION["points"], 2.76, 0.92, 20.0)
    assert points.leadStdDev == pytest.approx((2 * one_side) ** 0.5, abs=0.05)
    assert one_side > total_variance(20.0, LEAGUE_DISPERSION["points"], 2.76, 1.0, 20.0)


@pytest.mark.asyncio
async def test_the_breakdown_says_where_every_expected_game_went(monkeypatch):
    setup = _points_matchup([_day(1), _day(2)])
    setup["mine"] = [_entry(101), _entry(102, slot=1, injury="OUT"), _entry(103, slot=1)]
    setup["my_games"] = {101: [_day(1), _day(2)], 102: [_day(1), _day(2)], 103: [_day(1)]}
    setup["per_game"] |= {102: {"points": 10.0}, 103: {"points": 10.0}}
    analysis = await _analyze(monkeypatch, **setup)
    rate = "a player who is not ruled out is counted for 92% of his team's games"
    assert analysis.expectedGamesBreakdown == [
        "Player 102: 2 scheduled, 0 expected (OUT)",
        f"Everyone else: 3 scheduled, 2.76 expected ({rate})",
        "5 scheduled - 2.24 discounted = 2.76 expected",
    ]
    assert (analysis.yourGamesRemaining, analysis.yourExpectedGames) == (5, 2.76)
    # a side with nobody singled out gets the one line, with nothing to add up
    assert analysis.opponentExpectedGamesBreakdown == [
        f"Every player: 2 scheduled, 1.84 expected ({rate})"
    ]


def test_the_method_text_states_the_rate_and_why():
    text = projection_method("2026-12-27")
    assert "then by 0.92" in text and "4 scheduled games count as 3.68" in text
    assert "nobody announced in advance" in text
    assert "missed games come in runs" in outcomes.METHOD


@pytest.mark.asyncio
async def test_a_percentage_range_carries_the_uncertain_games_too(monkeypatch):
    # Two of my shooters at 90% and 50% from the line: how many attempts each ends up taking
    # moves the team's FT%, so whether their games are played belongs in its spread.
    games = [_day(1), _day(2), _day(3)]
    analysis = await _analyze(
        monkeypatch,
        stat_ids=[20],
        mine=[_entry(101), _entry(102, slot=1)],
        theirs=[_entry(201)],
        my_games={101: games, 102: games},
        their_games={201: games},
        per_game={
            101: {"freeThrowsMade": 9.0, "freeThrowsAttempted": 10.0},
            102: {"freeThrowsMade": 5.0, "freeThrowsAttempted": 10.0},
            201: {"freeThrowsMade": 7.0, "freeThrowsAttempted": 10.0},
        },
        my_scores={"freeThrowPercentage": 0.0},
        their_scores={"freeThrowPercentage": 0.0},
    )
    ft = _category(analysis, "freeThrowPercentage")
    assert ft.yourProjected == pytest.approx(0.7)

    def half_width(probability: float) -> float:
        loads = [
            ShootingLoad(
                made=made * 2.76,
                attempted=10.0 * 2.76,
                attempt_variance=total_variance(
                    10.0, LEAGUE_DISPERSION["freeThrowsAttempted"], 2.76, probability, 20.0
                ),
                games=2.76,
                sample_games=20.0,
            )
            for made in (9.0, 5.0)
        ]
        return 1.2816 * percentage_variance(loads, 0.0, 0.0) ** 0.5

    measured = (ft.yourRange[1] - ft.yourRange[0]) / 2
    assert measured == pytest.approx(half_width(0.92), abs=0.0005)
    assert half_width(0.92) - half_width(1.0) > 0.003, "the difference this test can see"
