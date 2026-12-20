"""Backtest of the matchup projection (backtest.py, client.get_season_games / get_lineups).

The backtest's whole value is that it is honest, so the tests pin the properties that make it
so: a line for a week never moves when later games change, games a player sat out count as
scheduled, the odds are the live tool's own, and on simulated data that behaves the way the
model assumes the stated probabilities come true. Nothing here touches the network; the
league and the box scores are invented.
"""

from __future__ import annotations

import json
import math
import random
from datetime import date
from typing import Any

import pytest

from espn_fantasy_basketball_mcp import backtest as bt
from espn_fantasy_basketball_mcp import outcomes
from espn_fantasy_basketball_mcp.analysis import _blend
from espn_fantasy_basketball_mcp.backtest import (
    BacktestData,
    Engine,
    PlayerWeek,
    as_of_line,
    collect_league_data,
    collect_pool_data,
    compare,
    pool_data,
    run_backtest,
)
from espn_fantasy_basketball_mcp.client import ESPNFantasyBasketballClient
from espn_fantasy_basketball_mcp.models import PlayerStats
from espn_fantasy_basketball_mcp.review import SUMMED
from tests.fixture_espn import FixtureESPN, use_fixtures
from tests.test_matchup_analysis import TODAY, _day, _entry
from tests.test_outcome_range import _analyze
from tests.test_review_and_transactions import add_game_logs, box

LEAGUE, YEAR = 12345, 2027


def game(points: float = 0.0, **stats: float) -> dict[str, float]:
    """One box score; anything not named is zero."""
    line = dict.fromkeys((*SUMMED, "minutes"), 0.0)
    line.update({"points": float(points), "minutes": 30.0, **stats})
    return line


def league(
    games: dict[int, dict[int, dict[str, float] | None]],
    lineups: dict[int, dict[int, dict[int, list[int]]]],
    windows: dict[int, tuple[int, int]],
    **extra: Any,
) -> BacktestData:
    fields: dict[str, Any] = {
        "season": YEAR,
        "firstDay": "2026-10-20",
        "windows": windows,
        "categories": ["points"],
        "games": games,
        "lineups": lineups,
    }
    return BacktestData(**{**fields, **extra})


# ------------------------------------------------------------------ the as-of line
def test_the_season_line_is_the_average_of_games_before_the_week_only():
    games = {1: game(10), 3: game(20), 5: None, 8: game(90), 9: game(90)}
    line = as_of_line("season", games, start=8)
    assert line.per_game["points"] == 15 and line.sample == 2 and line.source == "season"
    # nothing from the week itself or later can move it
    later = {**games, 8: game(0), 9: game(500), 12: game(1)}
    assert as_of_line("season", later, start=8) == line


def test_a_last_n_days_line_uses_that_window_and_falls_back_to_the_season():
    games = {1: game(10), 10: game(20), 14: game(40)}
    recent = as_of_line("last_7", games, start=15)  # days 8..14
    assert recent.per_game["points"] == 30 and recent.sample == 2 and recent.source == "last_7"
    assert as_of_line("last_15", games, start=15).per_game["points"] == pytest.approx(70 / 3)
    # the window is exactly seven days: day 8 is in it for a week starting day 15, day 7 is not
    assert as_of_line("last_7", {7: game(99), 8: game(10)}, start=15).per_game["points"] == 10
    # no game in the seven days before day 30: the season average stands in, and says so
    stale = as_of_line("last_7", games, start=30)
    assert stale.source == "season" and stale.per_game["points"] == pytest.approx(70 / 3)


def test_last_seasons_average_and_the_shrunk_line():
    games = {p: game(30) for p in range(1, 11)}  # ten games at 30
    prior = {**game(20), "games": 70.0}
    last = as_of_line("prior_season", games, start=20, prior=prior)
    assert last.per_game["points"] == 20 and last.sample == 70 and last.source == "prior_season"
    # ten games against ten games' weight of last season: halfway
    shrunk = as_of_line("season_shrunk", games, start=20, prior=prior)
    assert shrunk.per_game["points"] == 25 and shrunk.source == "season_shrunk"
    # before his first game only last season exists; a rookie has only this season
    assert as_of_line("season", games, start=1, prior=prior).source == "prior_season"
    rookie = as_of_line("season_shrunk", games, start=20)
    assert rookie.source == "season" and rookie.per_game["points"] == 30
    assert as_of_line("prior_season", games, start=1) is None
    with pytest.raises(ValueError, match="Invalid basis"):
        as_of_line("vibes", games, start=5)


def test_the_hindsight_blend_is_the_live_tools_blend():
    games = {p: game(30, rebounds=4, fieldGoalsMade=10, fieldGoalsAttempted=20) for p in (1, 2, 3)}
    projection = game(20, rebounds=8, fieldGoalsMade=8, fieldGoalsAttempted=16)
    mixed = as_of_line("blend", games, start=10, projection=projection)
    live = _blend(
        PlayerStats(playerId=1, playerName="x", timeframe="projections", **projection),
        PlayerStats(playerId=1, playerName="x", timeframe="season", gamesPlayed=3, **games[1]),
    )
    for name in ("points", "rebounds", "fieldGoalsMade", "fieldGoalsAttempted"):
        assert mixed.per_game[name] == pytest.approx(getattr(live, name))
    assert mixed.source == "blend" and mixed.sample == 3
    # no games yet: the projection alone, as line_for does
    assert as_of_line("blend", games, start=1, projection=projection).source == "projections"
    assert (
        as_of_line("projections", games, start=10, projection=projection).per_game["points"] == 20
    )
    assert as_of_line("projections", games, start=10).source == "season"


# ---------------------------------------------------------------- one team, one week
def test_games_he_sat_out_are_scheduled_and_days_off_are_not():
    games = {1: {p: game(10) for p in range(1, 8)} | {8: game(30), 9: None, 11: game(20)}}
    engine = Engine(league(games, {}, {2: (8, 14)}), games_factor=1.0)
    week = [PlayerWeek(1, (8, 9, 10, 11))]  # day 10: his team did not play
    actual = engine.actual(week)
    assert (actual.scheduled, actual.played, actual.totals["points"]) == (3, 2, 50)
    forecast = engine.forecast("season", week, start=8)
    assert forecast.totals["points"] == 30  # 10 a game x 3 scheduled
    assert forecast.played_line["points"] == 20  # 10 a game x the 2 he played
    assert forecast.player_weeks == 1 and forecast.fallbacks == forecast.missing == 0
    # a starter with no games that week is not a player-week at all
    assert engine.forecast("season", [PlayerWeek(1, (10,))], start=8).player_weeks == 0


def test_fallbacks_and_missing_lines_are_counted():
    games = {1: {8: game(30)}, 2: {1: game(10), 8: game(10)}}
    engine = Engine(league(games, {}, {2: (8, 14)}), games_factor=1.0)
    forecast = engine.forecast("last_7", [PlayerWeek(1, (8,)), PlayerWeek(2, (8,))], start=8)
    assert forecast.player_weeks == 2
    assert forecast.missing == 1, "player 1 has no game before the week: projected as zero"
    assert forecast.fallbacks == 0 and forecast.totals["points"] == 10
    late = engine.forecast("last_7", [PlayerWeek(2, (8,))], start=9)
    assert late.fallbacks == 0  # day 8 is inside the seven days before day 9
    assert engine.forecast("last_7", [PlayerWeek(2, (20,))], start=20).player_weeks == 0


def test_the_games_factor_scales_the_projection_and_widens_it():
    games = {1: {p: game(10 + p % 3) for p in range(1, 15)} | {15: game(10), 16: game(10)}}
    data = league(games, {}, {3: (15, 21)})
    week = [PlayerWeek(1, (15, 16))]
    full = Engine(data, games_factor=1.0).forecast("season", week, start=15)
    part = Engine(data, games_factor=0.5).forecast("season", week, start=15)
    assert part.totals["points"] == pytest.approx(full.totals["points"] / 2)
    # two coin-flip games are less certain than two sure ones, though they add up to less
    assert part.sd("points") > full.sd("points")
    for bad in (0.0, 1.2):
        with pytest.raises(ValueError, match="games_factor"):
            Engine(data, games_factor=bad)


def test_compare_scores_each_category_and_flips_the_ones_where_lower_wins():
    history = {p: game(20, turnovers=2, freeThrowsMade=4, freeThrowsAttempted=5) for p in (1, 2, 3)}
    weak = {p: game(10, turnovers=1, freeThrowsMade=1, freeThrowsAttempted=5) for p in (1, 2, 3)}
    games = {
        1: history | {8: game(25, turnovers=3, freeThrowsMade=1, freeThrowsAttempted=4)},
        2: weak | {8: game(30, turnovers=3, freeThrowsMade=3, freeThrowsAttempted=4)},
    }
    engine = Engine(league(games, {}, {2: (8, 14)}))
    a, b = [PlayerWeek(1, (8,))], [PlayerWeek(2, (8,))]
    result = compare(
        ["points", "turnovers", "freeThrowPercentage", "blocks"],
        {"turnovers"},
        engine.forecast("season", a, 8),
        engine.forecast("season", b, 8),
        engine.actual(a),
        engine.actual(b),
    )
    # team 1 projects more points, more turnovers (a loss) and the better FT%; no blocks at all
    assert result.projected == ["win", "loss", "win", "tie"]
    assert result.actual == ["loss", "tie", "loss", "tie"]
    points, turnovers, ft, blocks = result.outcomes
    assert points.win > 0.5 > turnovers.win and ft.win > 0.5
    assert (blocks.win, blocks.tie, blocks.loss) == (0.0, 1.0, 0.0)


# ------------------------------------------------------------------ the whole league
def small_league(weeks: int = 3) -> BacktestData:
    """Four one-player teams; player N scores 10 x N every day he plays, and plays daily."""
    days = 7 * (weeks + 1)
    games = {pid: {p: game(10 * pid) for p in range(1, days + 1)} for pid in (1, 2, 3, 4)}
    windows = {w: (7 * w + 1, 7 * w + 7) for w in range(1, weeks + 1)}
    lineups = {
        w: {team: {team: list(range(first, last + 1))} for team in (1, 2, 3, 4)}
        for w, (first, last) in windows.items()
    }
    matchups = {w: [(1, 2), (3, 4)] for w in windows}
    return league(games, lineups, windows, matchups=matchups)


def test_every_universe_counts_its_matchups_and_a_sure_thing_is_always_right():
    report = run_backtest(small_league(), reshuffles=5, games_factor=1.0)
    assert report.matchupPeriods == [1, 2, 3] and report.source == "league"
    by_name = {u.name: u for u in report.universes}
    assert [u.name for u in report.universes] == ["league", "allPlay", "shuffled"]
    assert (by_name["league"].matchups, by_name["league"].teamWeeks) == (6, 12)
    assert by_name["allPlay"].matchups == 18  # six pairs of four teams, three weeks
    assert by_name["shuffled"].matchups == 90  # five deals a week
    for universe in report.universes:
        assert universe.gamesPlayedRate == 1.0
        season = universe.bases[0]
        assert season.basis == "season" and not season.hindsight
        assert season.categoryCalls == universe.matchups and season.categoryAccuracy == 1.0
        assert season.matchupAccuracy == 1.0 and season.meanAbsCategoryWinError <= 0.05
        assert season.accuracyRange == [1.0, 1.0] and season.accuracyVsSeason is None
        assert season.categories[0].actualOverProjected == 1.0
        assert season.categories[0].perGameActualOverLine == 1.0
        assert season.calibration[-1].probabilityRange == "90-100%"
        assert [w.matchupPeriod for w in universe.weeks] == [1, 2, 3]
        assert universe.weeks[0].window == ["2026-10-27", "2026-11-02"]
    # no projections and no last season in the data: those bases are left out, not faked
    assert [b.basis for b in by_name["league"].bases] == ["season", "last_7", "last_15", "last_30"]
    assert not any("hindsight" in note for note in report.notes)


def test_a_run_repeats_exactly_and_the_seed_only_moves_the_shuffles():
    data = small_league()
    first, again = run_backtest(data, seed=3), run_backtest(data, seed=3)
    assert first == again
    other = run_backtest(data, seed=4)
    assert other.universes[0] == first.universes[0] and other.universes[1] == first.universes[1]


def test_choosing_bases_universes_and_periods():
    data = small_league()
    data.projections = {pid: game(10 * pid) for pid in (1, 2, 3, 4)}
    report = run_backtest(data, bases=["blend"], universes=["allPlay"], matchup_periods=[2, 3])
    assert report.matchupPeriods == [2, 3] and [u.name for u in report.universes] == ["allPlay"]
    season, blend = report.universes[0].bases
    assert (season.basis, blend.basis, blend.hindsight) == ("season", "blend", True)
    assert blend.accuracyVsSeason == 0.0 and blend.accuracyVsSeasonRange == [0.0, 0.0]
    assert any("as it stands today" in note for note in report.notes)
    for kwargs, message in (
        ({"bases": ["vibes"]}, "Invalid basis"),
        ({"universes": ["multiverse"]}, "Invalid universe"),
        ({"matchup_periods": [9]}, "No finished matchup period"),
        ({"reshuffles": 0}, "reshuffles"),
        ({"games_factor": 0}, "games_factor"),
    ):
        with pytest.raises(ValueError, match=message):
            run_backtest(data, **kwargs)


def test_missed_games_show_up_as_a_low_played_rate_not_as_a_per_game_miss():
    data = small_league()
    for pid in (1, 2, 3, 4):  # everybody sits out one game in four from day 8 on
        for period in range(8, 29, 4):
            data.games[pid][period] = None
    report = run_backtest(data, universes=["league"], games_factor=1.0)
    universe = report.universes[0]
    assert universe.gamesScheduled == 84 and universe.gamesPlayed == 60
    points = universe.bases[0].categories[0]
    assert points.actualOverProjected == pytest.approx(60 / 84, abs=0.001)
    assert points.perGameActualOverLine == 1.0, "in the games he played he was exactly his line"
    # counting each game as the share really played removes the bias in the totals
    fixed = run_backtest(data, universes=["league"], games_factor=60 / 84)
    assert fixed.universes[0].bases[0].categories[0].actualOverProjected == pytest.approx(
        1, abs=0.01
    )
    assert fixed.gamesFactor == pytest.approx(60 / 84)


def test_box_scores_are_reconciled_against_espns_own_score():
    data = small_league(weeks=1)
    data.official = {1: {1: {"points": 70.0}, 2: {"points": 140.0}, 9: {"points": 1.0}}}
    assert "match ESPN's matchup score for 2 of 2" in run_backtest(data).reconciliation
    data.official[1][2]["points"] = 150.0
    text = run_backtest(data).reconciliation
    assert "1 of 2" in text and "period 1 team 2 points +10" in text
    data.official = {}
    assert run_backtest(data).reconciliation is None


def test_the_data_survives_a_round_trip_through_json():
    data = small_league(weeks=1)
    data.games[1][3] = None
    data.priors = {1: {**game(9), "games": 60.0}}
    again = BacktestData.model_validate_json(data.model_dump_json())
    assert again == data and again.games[1][3] is None and again.windows[1] == (8, 14)
    assert run_backtest(again) == run_backtest(data)


def test_an_empty_league_reports_nothing_to_test():
    report = run_backtest(league({}, {}, {}))
    assert report.universes == [] and report.matchupPeriods == []
    assert "No finished matchup period" in report.notes[0]


# ------------------------------------------- do the stated probabilities come true?
def _poisson(rng: random.Random, mean: float) -> float:
    limit, k, p = math.exp(-mean), 0, 1.0
    while True:
        p *= rng.random()
        if p <= limit:
            return float(k)
        k += 1


def simulated_league(
    miss: float = 0.0, weeks: int = 14, seed: int = 7, together: float = 0.0
) -> BacktestData:
    """Eight teams of six whose box scores are Poisson draws around fixed means.

    That is the world the range of outcomes assumes (rebounds, assists and steals are close
    to Poisson in the league-typical figures), so its probabilities should come true here.
    With `miss`, each game is sat out with that probability and nothing warns of it. With
    `together`, that share of player-weeks is all or nothing: he sits the whole week with
    probability `miss`, or plays all of it. The rest are missed one game at a time.
    """
    rng = random.Random(seed)
    stats = ("rebounds", "assists", "steals")
    means = {pid: {s: rng.uniform(1.0, 9.0) for s in stats} for pid in range(1, 49)}
    days = 7 * (weeks + 4)
    games: dict[int, dict[int, dict[str, float] | None]] = {}
    for pid, mean in means.items():
        games[pid] = {}
        whole_week: dict[int, bool | None] = {}  # week -> sits it all, plays it all, or None
        for period in range(1 + pid % 2, days + 1, 2):  # a game every other day
            week = (period - 1) // 7
            if week not in whole_week:
                whole_week[week] = rng.random() < miss if rng.random() < together else None
            fate = whole_week[week]
            sat = rng.random() < miss if fate is None else fate
            games[pid][period] = None if sat else game(**{s: _poisson(rng, mean[s]) for s in stats})
    windows = {w: (7 * (w + 3) + 1, 7 * (w + 3) + 7) for w in range(1, weeks + 1)}
    lineups = {
        w: {
            team: {pid: list(range(a, b + 1)) for pid in range(6 * team - 5, 6 * team + 1)}
            for team in range(1, 9)
        }
        for w, (a, b) in windows.items()
    }
    return league(games, lineups, windows, categories=list(stats))


def test_in_a_world_that_matches_the_model_the_probabilities_come_true():
    report = run_backtest(
        simulated_league(), universes=["allPlay"], bases=["season"], games_factor=1.0
    )
    season = report.universes[0].bases[0]
    assert season.categoryCalls > 1000
    assert 0.74 <= season.intervalCoverage <= 0.88, "80% ranges should hold about 80%"
    for row in season.calibration:
        if row.calls >= 100:
            assert abs(row.meanProbability - row.observed) < 0.08, row
    assert season.brierScore < 0.2, "better than a coin flip (0.25)"
    for category in season.categories:
        assert category.actualOverProjected == pytest.approx(1.0, abs=0.03)


def test_unannounced_missed_games_make_the_ranges_too_narrow_and_the_factor_repairs_it():
    data = simulated_league(miss=0.15)
    every_game = {"universes": ["allPlay"], "bases": ["season"], "games_factor": 1.0}
    plain = run_backtest(data, **every_game).universes[0]
    assert plain.gamesPlayedRate == pytest.approx(0.85, abs=0.02)
    honest = run_backtest(simulated_league(), **every_game)
    assert plain.bases[0].intervalCoverage < honest.universes[0].bases[0].intervalCoverage - 0.1
    assert plain.bases[0].categories[0].actualOverProjected == pytest.approx(0.85, abs=0.03)
    assert plain.bases[0].categories[0].perGameActualOverLine == pytest.approx(1.0, abs=0.03)
    repaired = run_backtest(
        data, universes=["allPlay"], bases=["season"], games_factor=plain.gamesPlayedRate
    ).universes[0]
    assert repaired.bases[0].intervalCoverage > plain.bases[0].intervalCoverage + 0.1
    assert repaired.bases[0].categoryAccuracy == pytest.approx(
        plain.bases[0].categoryAccuracy, abs=0.01
    ), "a flat discount on both teams does not change who is ahead"


@pytest.mark.parametrize("together", [0.0, 1.0])
def test_the_ranges_hold_whether_games_are_missed_one_by_one_or_in_runs(monkeypatch, together):
    # A world where one game in five is missed, either each on its own or a whole week at a
    # time. Told which world it is in, the model's 80% ranges hold about 80% of results.
    data = simulated_league(miss=0.2, together=together, weeks=20)
    run = {"universes": ["allPlay"], "bases": ["season"], "games_factor": 0.8}
    monkeypatch.setattr(outcomes, "MISSED_GAMES_TOGETHER", together)
    told = run_backtest(data, **run).universes[0]
    assert told.gamesPlayedRate == pytest.approx(0.8, abs=0.03)
    assert 0.74 <= told.bases[0].intervalCoverage <= 0.88
    assert told.bases[0].categories[0].actualOverProjected == pytest.approx(1.0, abs=0.04)
    if together:
        # and treating a world of whole weeks missed as coin flips leaves them too narrow
        monkeypatch.setattr(outcomes, "MISSED_GAMES_TOGETHER", 0.0)
        untold = run_backtest(data, **run).universes[0]
        assert untold.bases[0].intervalCoverage < told.bases[0].intervalCoverage - 0.08


# ----------------------------------------------- the odds are the live tool's own
async def test_the_backtests_odds_match_analyze_matchup(monkeypatch):
    """Same players, same lines, same games left: the backtest must say what the tool says."""
    history = {
        101: [game(p, rebounds=r, fieldGoalsMade=p / 2 - 2, fieldGoalsAttempted=p - 2)
              for p, r in ((18, 4), (26, 8)) * 10],
        201: [game(p, rebounds=r, fieldGoalsMade=p / 2 - 3, fieldGoalsAttempted=p)
              for p, r in ((14, 9), (26, 5)) * 10],
    }  # fmt: skip
    per_game = {
        pid: {name: sum(g[name] for g in logs) / len(logs) for name in SUMMED if logs[0][name]}
        for pid, logs in history.items()
    }
    upcoming = {101: [_day(0), _day(1), _day(3)], 201: [_day(0), _day(2)]}
    analysis = await _analyze(
        monkeypatch,
        stat_ids=[0, 6, 19],
        mine=[_entry(101)],
        theirs=[_entry(201)],
        my_games={101: upcoming[101]},
        their_games={201: upcoming[201]},
        per_game=per_game,
        my_scores={"points": 0.0, "rebounds": 0.0, "fieldGoalPercentage": 0.0},
        their_scores={"points": 0.0, "rebounds": 0.0, "fieldGoalPercentage": 0.0},
        season_games=20,
        logs=history,
    )

    start = 41  # twenty games on days 1, 3, .. 39, then the week
    offsets = {
        pid: [(date.fromisoformat(d) - TODAY).days for d in upcoming[pid]] for pid in upcoming
    }
    games = {
        pid: {2 * i + 1: logs[i] for i in range(20)} | {start + o: game(1) for o in offsets[pid]}
        for pid, logs in history.items()
    }
    data = league(games, {}, {1: (start, start + 6)})
    engine = Engine(data)
    mine = [PlayerWeek(101, tuple(range(start, start + 7)))]
    theirs = [PlayerWeek(201, tuple(range(start, start + 7)))]
    result = compare(
        ["points", "rebounds", "fieldGoalPercentage"],
        set(),
        engine.forecast("season", mine, start),
        engine.forecast("season", theirs, start),
        engine.actual(mine),
        engine.actual(theirs),
    )
    by_category = {c.category: c for c in analysis.categoryProjections}
    for category, outcome in zip(
        ("points", "rebounds", "fieldGoalPercentage"), result.outcomes, strict=True
    ):
        live = by_category[category]
        assert 0.02 < outcome.win < 0.98, "a real probability, not a foregone conclusion"
        assert outcome.win == pytest.approx(live.winProbability, abs=0.002), category
        assert outcome.loss == pytest.approx(live.lossProbability, abs=0.002), category
    assert engine.forecast("season", mine, start).totals["points"] == pytest.approx(
        by_category["points"].yourProjected
    )


# ------------------------------------------------------------- hypothetical league
def pool_players(count: int = 6, days: int = 30) -> dict[int, dict[str, Any]]:
    """Player N plays every day for 10 x N minutes; ESPN-shaped get_season_games output."""
    return {
        pid: {
            "name": f"Player {pid}",
            "games": {p: game(pid, minutes=10.0 * pid) for p in range(1, days + 1)},
            "projection": game(pid),
            "prior": None,
        }
        for pid in range(1, count + 1)
    }


def test_the_pool_league_uses_only_what_was_visible_before_each_week():
    players = pool_players()
    for period in range(8, 31):
        players[6]["games"][period] = None  # the minutes leader goes down for good on day 8
    data = pool_data(YEAR, date(2026, 10, 20), players, teams=2, team_size=2, seed=1)
    # opening day is a Tuesday: week 1 is days 1-6, then Monday-to-Sunday weeks; the week in
    # progress on day 30 (27-33) is left out, and so is week 1, which has no minutes before it
    assert data.windows == {2: (7, 13), 3: (14, 20), 4: (21, 27)}
    assert data.source == "pool" and data.matchups == {}
    picked = {
        w: sorted(pid for team in teams.values() for pid in team)
        for w, teams in data.lineups.items()
    }
    assert picked[2] == [3, 4, 5, 6], "the four with the most minutes before day 7"
    assert picked[3] == [2, 3, 4, 5], "he has now missed his team's last three games"
    assert all(len(team) == 2 for teams in data.lineups.values() for team in teams.values())
    assert data.lineups[2][1][next(iter(data.lineups[2][1]))] == list(range(7, 14))
    assert data.projections[3]["points"] == 3 and data.priors == {}

    report = run_backtest(data)
    assert [u.name for u in report.universes] == ["allPlay", "shuffled"]
    assert any("Hypothetical league" in note for note in report.notes)
    assert pool_data(YEAR, date(2026, 10, 20), players, teams=2, team_size=2, seed=1) == data
    with pytest.raises(ValueError, match="teams must be at least 2"):
        pool_data(YEAR, date(2026, 10, 20), players, teams=1)
    # not enough startable players for the league asked for: no weeks, not smaller teams
    assert pool_data(YEAR, date(2026, 10, 20), players, teams=10).windows == {}


# ------------------------------------------------------------------- ESPN requests
def stat_set(period: int, season: int = YEAR, team: int = 2, **stats: float) -> dict[str, Any]:
    entry = box(period, season, **stats)
    entry["proTeamId"] = team
    return entry


def kona(pid: int, name: str, sets: list[dict[str, Any]]) -> dict[str, Any]:
    return {"id": pid, "player": {"id": pid, "fullName": name, "stats": sets}}


class FakeESPN:
    """Answers kona_player_info and the season record; remembers what was asked."""

    def __init__(self, players: list[dict[str, Any]], current_period: int | None = 30):
        self.players, self.current_period = players, current_period
        self.requests: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, url, params=None, headers=None):
        if url.endswith(f"/seasons/{YEAR}"):
            return {"currentScoringPeriod": {"id": self.current_period}}
        wanted = json.loads(headers["x-fantasy-filter"])["players"]
        self.requests.append((url, wanted))
        if "filterIds" in wanted:
            return {"players": [p for p in self.players if p["id"] in wanted["filterIds"]["value"]]}
        return {"players": self.players[wanted["offset"] : wanted["offset"] + wanted["limit"]]}


@pytest.fixture
def fake_espn(monkeypatch) -> FakeESPN:
    averages = {"averageStats": {"0": 21.5, "6": 7.0, "40": 33.0}}
    players = [
        kona(
            1,
            "Traded Guard",
            [
                stat_set(3, pts=20, reb=5, team=12),
                stat_set(5, min=0, team=12),  # his team played, he did not
                {**stat_set(7, team=7), "stats": {}},  # ESPN sends an empty set for those
                stat_set(9, pts=30, team=7),
                stat_set(9, season=YEAR - 1, pts=99),  # last season's day 9
                {"seasonId": YEAR, "statSourceId": 1, "statSplitTypeId": 0, "stats": {}, **averages},
                {"seasonId": YEAR, "statSourceId": 0, "statSplitTypeId": 0, "stats": {"42": 2}, **averages},
                {
                    "seasonId": YEAR - 1,
                    "statSourceId": 0,
                    "statSplitTypeId": 0,
                    "stats": {"42": 70.0},
                    "averageStats": {"0": 18.0, "6": 6.0},
                },
            ],
        ),
        kona(2, "Rookie", [stat_set(4, pts=8)]),
        *[kona(pid, f"Extra {pid}", []) for pid in range(3, 60)],
    ]  # fmt: skip
    fake = FakeESPN(players)

    async def fake_make_request(self, url, params=None, headers=None):
        return await fake(url, params, headers)

    monkeypatch.setattr(ESPNFantasyBasketballClient, "_make_request", fake_make_request)
    return fake


async def test_season_games_keep_the_games_he_sat_out(fake_espn):
    client = ESPNFantasyBasketballClient(LEAGUE, YEAR)
    got = await client.get_season_games(player_ids=[2, 1, 1])
    guard = got[1]
    assert guard["name"] == "Traded Guard" and list(guard["games"]) == [3, 5, 7, 9]
    assert guard["games"][3]["points"] == 20 and guard["games"][3]["rebounds"] == 5
    assert guard["games"][5] is None and guard["games"][7] is None
    assert guard["games"][9]["points"] == 30, "last season's day 9 is not this season's"
    assert guard["projection"]["points"] == 21.5 and guard["projection"]["minutes"] == 33
    assert guard["prior"] == {**guard["prior"], "points": 18.0, "rebounds": 6.0, "games": 70.0}
    assert got[2]["projection"] is None and got[2]["prior"] is None
    url, wanted = fake_espn.requests[0]
    assert url.endswith(f"/leagues/{LEAGUE}") and wanted["filterIds"]["value"] == [1, 2]
    assert wanted["filterStatsForTopScoringPeriodIds"]["additionalValue"] == [
        f"00{YEAR}",
        f"10{YEAR}",
        f"00{YEAR - 1}",
    ]


async def test_season_games_by_ownership_come_from_the_public_league_in_batches(fake_espn):
    client = ESPNFantasyBasketballClient(1, YEAR)
    got = await client.get_season_games(top_owned=55, league_defaults=True)
    assert len(got) == 55
    assert all(url.endswith("/leaguedefaults/1") for url, _ in fake_espn.requests)
    assert [(w["offset"], w["limit"]) for _, w in fake_espn.requests] == [(0, 50), (50, 5)]
    assert fake_espn.requests[0][1]["sortPercOwned"] == {"sortPriority": 1, "sortAsc": False}
    for kwargs in ({}, {"player_ids": [1], "top_owned": 5}):
        with pytest.raises(ValueError, match="exactly one"):
            await client.get_season_games(**kwargs)
    with pytest.raises(ValueError, match="player_id"):
        await client.get_season_games(player_ids=[0])
    assert await client.get_current_scoring_period() == 30


async def test_the_pool_is_fetched_without_a_league_and_dated_from_todays_period(fake_espn):
    for player in fake_espn.players[:12]:
        pid = player["id"]
        player["player"]["stats"] = [stat_set(p, pts=pid, min=10 + pid) for p in range(1, 30)]
    client = ESPNFantasyBasketballClient(1, YEAR)
    data = await collect_pool_data(client, pool=12, today=date(2026, 11, 18), teams=2, team_size=3)
    assert data.firstDay == "2026-10-20" and data.source == "pool" and len(data.games) == 12
    assert sorted(data.windows) == [2, 3, 4] and data.windows[2] == (7, 13)
    assert sorted(pid for team in data.lineups[2].values() for pid in team) == [7, 8, 9, 10, 11, 12]
    fake_espn.current_period = None
    with pytest.raises(ValueError, match="scoring period"):
        await collect_pool_data(client, pool=12)


# ------------------------------------------------------- the league, end to end
@pytest.fixture
def espn(monkeypatch) -> FixtureESPN:
    monkeypatch.setenv("ESPN_LEAGUE_ID", str(LEAGUE))
    monkeypatch.setenv("ESPN_YEAR", str(YEAR))
    return use_fixtures(monkeypatch)


async def test_stored_lineups_are_read_per_day_and_not_left_in_the_cache(espn):
    client = ESPNFantasyBasketballClient(LEAGUE, YEAR)
    lineups = await client.get_lineups(4)
    assert set(lineups) == {3, 5, 8, 12}
    assert lineups[8] == {1001: 0, 1002: 3, 1003: 1, 1004: 12}
    assert [p["scoringPeriodId"] for _, p, _ in espn.requests_for("league_mRoster.json")] == ["4"]
    assert ESPNFantasyBasketballClient.cache_stats()["entries"] == 0
    with pytest.raises(ValueError, match="scoring_period"):
        await client.get_lineups(0)


async def test_the_league_is_collected_from_lineups_matchups_and_game_logs(espn):
    add_game_logs(
        espn,
        {
            1001: [box(2, pts=20, reb=5), box(4, pts=30), box(5, min=0), box(9, pts=99)],
            2001: [box(2, pts=10, reb=12), box(3, pts=14)],
        },
    )
    client = ESPNFantasyBasketballClient(LEAGUE, YEAR)
    data = await collect_league_data(client)
    # frozen on the last day of matchup period 2: only period 1 (Oct 20-25) is finished
    assert data.windows == {1: (1, 6)} and data.firstDay == "2026-10-20"
    assert data.categories[0] == "points" and "freeThrowPercentage" in data.categories
    assert data.lowerWins == ["turnovers"] and data.source == "league"
    assert sorted(data.matchups[1]) == [(8, 3), (12, 5)]
    # bench and IR days are not starts; every other day of the week is
    assert data.lineups[1][8] == {pid: [1, 2, 3, 4, 5, 6] for pid in (1001, 1002, 1003)}
    assert data.games[1001][4]["points"] == 30 and data.games[1001][5] is None
    assert 9 in data.games[1001], "the log runs past the week; the line never reads that far"
    assert set(data.official[1]) == {3, 5, 8, 12} and "points" in data.official[1][8]
    days = [int(p["scoringPeriodId"]) for _, p, _ in espn.requests_for("league_mRoster.json")]
    assert sorted(days) == [1, 2, 3, 4, 5, 6], "one roster request per day, no repeats"

    report = run_backtest(data)
    league_universe = report.universes[0]
    assert league_universe.name == "league" and league_universe.matchups == 2
    assert league_universe.gamesScheduled == 5 and league_universe.gamesPlayed == 4
    assert "team-week stats" in report.reconciliation
    assert any("first matchup period has no games before it" in n for n in report.notes)
    unfinished = await collect_league_data(client, [2])  # still being played
    assert unfinished.windows == {} and unfinished.games == {} and unfinished.lineups == {}


def test_the_module_lists_what_it_tests():
    assert set(bt.BASIS_DESCRIPTIONS) == set(bt.BASES)
    assert set(bt.UNIVERSE_DESCRIPTIONS) == set(bt.UNIVERSES)
    assert bt.REFERENCE_BASIS in bt.AS_OF_BASES and not set(bt.HINDSIGHT_BASES) & set(
        bt.AS_OF_BASES
    )


# ------------------------------------------------------------------- the script
def _script():
    import importlib.util
    import sys
    from pathlib import Path

    scripts = Path(__file__).resolve().parent.parent / "scripts"
    sys.path.insert(0, str(scripts))  # it borrows verify_live's credential lookup
    spec = importlib.util.spec_from_file_location("backtest_script", scripts / "backtest.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_the_script_saves_reloads_and_prints_a_table(tmp_path, monkeypatch, capsys):
    script = _script()
    saved = tmp_path / "league.backtest.json"
    data = small_league()
    data.projections = {pid: game(10 * pid) for pid in (1, 2, 3, 4)}
    saved.write_text(data.model_dump_json())
    again = tmp_path / "copy.backtest.json"
    monkeypatch.setattr(
        "sys.argv",
        ["backtest.py", "--load", str(saved), "--save", str(again), "--periods", "2", "3"],
    )
    assert script.main() == 0
    out = capsys.readouterr().out
    assert BacktestData.model_validate_json(again.read_text()) == data
    assert "keep this one out of git" not in out, "*.backtest.json is gitignored"
    assert "espn_s2" not in again.read_text().lower() and "swid" not in again.read_text().lower()
    assert "matchup periods [2, 3]" in out and "== allPlay" in out and "== shuffled" in out
    assert "blend*" in out and "* uses ESPN's projection as it stands today" in out
    assert "said" in out and "won" in out and "100.0%" in out

    monkeypatch.setattr("sys.argv", ["backtest.py", "--load", str(saved), "--json"])
    assert script.main() == 0
    assert json.loads(capsys.readouterr().out)["matchupPeriods"] == [1, 2, 3]


def test_the_script_needs_a_league_unless_public_and_never_prints_cookies(
    tmp_path, monkeypatch, capsys
):
    script = _script()
    for key in ("ESPN_LEAGUE_ID", "ESPN_S2", "ESPN_SWID", "ESPN_YEAR", "ESPN_TEAM_ID"):
        monkeypatch.delenv(key, raising=False)
    empty = tmp_path / "none.json"
    empty.write_text("{}")
    monkeypatch.setattr("sys.argv", ["backtest.py", "--config", str(empty)])
    with pytest.raises(SystemExit, match="Use --public"):
        script.main()

    monkeypatch.setenv("ESPN_LEAGUE_ID", str(LEAGUE))
    monkeypatch.setenv("ESPN_S2", "secret-s2-value")
    monkeypatch.setenv("ESPN_SWID", "{SECRET-SWID}")
    client = script._league_client(
        script.argparse.Namespace(config=str(empty), server=None, year=YEAR)
    )
    assert client.league_id == LEAGUE and client.cookies["espn_s2"] == "secret-s2-value"
    assert "secret" not in capsys.readouterr().out.lower()
