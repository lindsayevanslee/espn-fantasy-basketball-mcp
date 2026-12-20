"""Backtest: what the per-game numbers said before each finished week, against what happened.

analyze_matchup projects a category as per-game average x scheduled games and puts odds on it
(see outcomes.py). This module replays that arithmetic over weeks that are already played,
using only what was known before each week started, and scores it against the box scores:

- The per-game line for a week is rebuilt from the player's game log up to the day before the
  week (season to date, or the last 7 / 15 / 30 days), never from today's averages.
- Scheduled games come from the same log: ESPN keeps an entry for every game a player's NBA
  team played, empty when he sat out (see client.get_season_games).
- A team is a set of player-weeks: a player and the days he was in a starting slot.

One league's real schedule is a small sample (a handful of matchups a week), so the same
lineups are also scored in every pairing ("allPlay") and dealt at random into hypothetical
teams ("shuffled"). ``pool_data`` goes further and builds a league that never existed from
the most-played NBA players, which needs no league at all.

Everything here except ``collect_league_data`` / ``collect_pool_data`` is arithmetic on plain
data; ``BacktestData`` can be saved and reloaded, so a run can be repeated offline.
"""

from __future__ import annotations

import asyncio
import itertools
import math
import random
import statistics
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import NormalDist
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from .analysis import blend_season_weight
from .constants import GAME_LOG_GAMES, GAME_PLAYED_RATE, SLOT_BENCH, SLOT_IR
from .models import (
    BacktestBasis,
    BacktestCalibrationBin,
    BacktestCategory,
    BacktestReport,
    BacktestUniverse,
    BacktestWeek,
)
from .outcomes import (
    CONFIDENCE,
    COUNTING_TIE_BAND,
    CategoryOutcome,
    PlayerDispersion,
    ShootingLoad,
    category_outcome,
    dispersion_from_logs,
    dispersion_ratio,
    matchup_odds,
    percentage_variance,
    total_variance,
)
from .review import PERCENTAGES, SUMMED

if TYPE_CHECKING:
    from .client import ESPNFantasyBasketballClient

Line = dict[str, float]

# Bases rebuilt from game logs as they stood before each week: fair tests
AS_OF_BASES = ("season", "last_7", "last_15", "last_30", "prior_season", "season_shrunk")
# Bases that need ESPN's projection, which is only available as it stands today
HINDSIGHT_BASES = ("projections", "blend")
BASES = AS_OF_BASES + HINDSIGHT_BASES
REFERENCE_BASIS = "season"
BASIS_DESCRIPTIONS = {
    "season": "Season-to-date average from games before the week",
    "last_7": "Average over the 7 days before the week (season to date when he had no game)",
    "last_15": "Average over the 15 days before the week (season to date when he had no game)",
    "last_30": "Average over the 30 days before the week (season to date when he had no game)",
    "prior_season": "Last season's average, the same every week (rookies: season to date)",
    "season_shrunk": (
        "Season to date pulled toward last season's average: games / (games + 10) on this season"
    ),
    "projections": "ESPN's season projection AS IT STANDS TODAY (hindsight)",
    "blend": (
        "analyze_matchup's default mix of ESPN's projection AS IT STANDS TODAY and the "
        "season-to-date average (hindsight)"
    ),
}
SHRINK_GAMES = 10.0  # season_shrunk: last season's average counts as this many games
UNIVERSES = ("league", "allPlay", "shuffled")
UNIVERSE_DESCRIPTIONS = {
    "league": "The matchups the league actually played",
    "allPlay": "Every pair of teams in each week, with the lineups they really started",
    "shuffled": (
        "Hypothetical teams: each week's started players dealt at random into teams of the "
        "usual size, every pair scored"
    ),
}
BOOTSTRAP_ROUNDS = 1000
_Z = NormalDist().inv_cdf(0.5 + CONFIDENCE / 2)
_BINS = ((0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.0))
_BENCH_SLOTS = (SLOT_BENCH, SLOT_IR)
DEFAULT_CATEGORIES = [
    "points",
    "rebounds",
    "assists",
    "steals",
    "blocks",
    "threePointMade",
    "fieldGoalPercentage",
    "freeThrowPercentage",
]

METHOD = (
    "For each finished matchup period, each player's per-game line is rebuilt from his game "
    "log up to the day before the period started, so nothing from the period itself (or "
    "later) is used. A team's projected category total is that line x the games his NBA team "
    "played on the days he was in a starting slot; the actual total is his box scores on "
    "those days. The lineup is the one that really played, so this tests the per-game "
    "numbers and the games-played assumption, not lineup choices. Win probabilities and 80% "
    "ranges come from the same functions analyze_matchup uses. Every scheduled game is "
    "counted as gamesFactor of a game (by default the rate analyze_matchup uses for a "
    "player who is not ruled out): ESPN only gives today's injury report, so the backtest "
    "cannot zero out a player who was listed OUT at the time the way the live tool does. "
    "Bases marked hindsight use ESPN's projection as it stands today, the only one ESPN "
    "returns. If ESPN revises it in season it has seen the weeks being tested. On 2026-12-20 "
    "it looked like a preseason projection that had not moved (closer to last season's "
    "scoring than this season's for 134 of 198 players; 12 players projected for more games "
    "than their teams had left), so the advantage is probably small, but one day's data "
    "cannot show that. allPlay and shuffled matchups reuse the same "
    "player-weeks, so they sharpen the estimate less than their counts suggest; "
    "accuracyRange resamples whole weeks and is the honest measure of how sure the numbers "
    "are. ESPN's last-7/15/30 averages are taken to be over days, not games."
)


class BacktestData(BaseModel):
    """Everything a backtest needs, as plain data that can be saved and reloaded."""

    season: int
    source: str = "league"  # or "pool"
    firstDay: str  # calendar day of scoring period 1 (ISO)
    # matchup period -> (first, last) scoring period; finished periods only
    windows: dict[int, tuple[int, int]]
    categories: list[str]
    lowerWins: list[str] = []
    # playerId -> scoring period -> box score, or None when his NBA team played without him
    games: dict[int, dict[int, Line | None]]
    names: dict[int, str] = {}
    projections: dict[int, Line] = {}  # ESPN's per-game projection today (hindsight)
    priors: dict[int, Line] = {}  # last season's per-game averages, with "games"
    # matchup period -> teamId -> playerId -> the scoring periods he was in a starting slot
    lineups: dict[int, dict[int, dict[int, list[int]]]] = {}
    matchups: dict[int, list[tuple[int, int]]] = {}  # the pairs that really played
    official: dict[int, dict[int, Line]] = {}  # ESPN's own matchup scores, to reconcile
    notes: list[str] = []  # anything the collection left out, carried into the report


@dataclass(frozen=True)
class AsOfLine:
    """A per-game line as it stood before a week."""

    per_game: Line
    sample: float  # games behind it
    source: str  # the basis it really came from (differs from the one asked for on fallback)


@dataclass(frozen=True)
class PlayerWeek:
    """A player and the days he was in a starting slot in one matchup period."""

    player_id: int
    periods: tuple[int, ...]


def _stats_only(line: Line) -> Line:
    return {name: float(line.get(name) or 0.0) for name in SUMMED}


def _mean(lines: Sequence[Line]) -> Line:
    return {name: statistics.fmean(float(g.get(name) or 0.0) for g in lines) for name in SUMMED}


def _mix(a: Line, b: Line, weight_b: float) -> Line:
    return {name: a[name] * (1.0 - weight_b) + b[name] * weight_b for name in SUMMED}


def as_of_line(
    basis: str,
    games: dict[int, Line | None],
    start: int,
    prior: Line | None = None,
    projection: Line | None = None,
) -> AsOfLine | None:
    """A player's per-game line on `basis` using only games before scoring period `start`.

    A basis with nothing to go on (no game in the last 7 days, no projection) falls back to
    the season-to-date average, then to last season's; the result's `source` says which was
    used. None when there is nothing at all (a rookie before his first game).
    """
    if basis not in BASES:
        raise ValueError(f"Invalid basis: {basis}. Must be one of {list(BASES)}")
    played = [(p, line) for p, line in games.items() if line is not None and p < start]
    n = len(played)
    season = AsOfLine(_mean([line for _, line in played]), float(n), "season") if n else None
    last = (
        AsOfLine(_stats_only(prior), float(prior.get("games") or 0.0), "prior_season")
        if prior
        else None
    )
    chosen: AsOfLine | None = None
    if basis.startswith("last_"):
        days = int(basis.removeprefix("last_"))
        recent = [line for p, line in played if p >= start - days]
        if recent:
            chosen = AsOfLine(_mean(recent), float(len(recent)), basis)
    elif basis == "prior_season":
        chosen = last
    elif basis == "season_shrunk":
        if season and last:
            weight = n / (n + SHRINK_GAMES)
            chosen = AsOfLine(_mix(last.per_game, season.per_game, weight), n + SHRINK_GAMES, basis)
    elif basis == "projections":
        if projection:
            chosen = AsOfLine(_stats_only(projection), float(n), basis)
    elif basis == "blend" and projection:
        if season:
            mixed = _mix(_stats_only(projection), season.per_game, blend_season_weight(n))
            chosen = AsOfLine(mixed, float(n), basis)
        else:
            chosen = AsOfLine(_stats_only(projection), 0.0, "projections")
    return chosen or season or last


def category_value(category: str, totals: Line) -> float | None:
    """A category's value from summed stats, unrounded (None: a percentage with no attempts)."""
    if category in PERCENTAGES:
        made, attempted = PERCENTAGES[category]
        tries = totals.get(attempted) or 0.0
        return (totals.get(made) or 0.0) / tries if tries else None
    return totals.get(category) or 0.0


@dataclass
class _Piece:
    """One player-week's share of a team's projection on one basis."""

    scheduled: int
    played: int
    totals: Line
    variance: Line
    loads: dict[str, ShootingLoad]
    played_line: Line  # per-game line x games actually played
    fallback: bool
    missing: bool


@dataclass
class Forecast:
    """A team's projection for one matchup period on one basis."""

    totals: Line = field(default_factory=dict)
    variance: Line = field(default_factory=dict)
    loads: dict[str, list[ShootingLoad]] = field(default_factory=dict)
    played_line: Line = field(default_factory=dict)
    player_weeks: int = 0
    fallbacks: int = 0
    missing: int = 0

    def value(self, category: str) -> float | None:
        return category_value(category, self.totals)

    def sd(self, category: str) -> float:
        if category in PERCENTAGES:
            return math.sqrt(percentage_variance(self.loads.get(category, []), 0.0, 0.0))
        return math.sqrt(self.variance.get(category, 0.0))


@dataclass
class Actual:
    """What a team's starters really did in one matchup period."""

    totals: Line
    scheduled: int
    played: int


class Engine:
    """Projections and actuals for sets of player-weeks, with the per-player work cached."""

    def __init__(self, data: BacktestData, games_factor: float = GAME_PLAYED_RATE):
        if not 0.0 < games_factor <= 1.0:
            raise ValueError("games_factor must be above 0 and at most 1")
        self.data = data
        self.games_factor = games_factor
        self._lines: dict[tuple[str, int, int], AsOfLine | None] = {}
        self._dispersion: dict[tuple[int, int], PlayerDispersion] = {}
        self._pieces: dict[tuple[str, int, tuple[int, ...], int], _Piece] = {}

    def line(self, basis: str, player_id: int, start: int) -> AsOfLine | None:
        key = (basis, player_id, start)
        if key not in self._lines:
            self._lines[key] = as_of_line(
                basis,
                self.data.games.get(player_id, {}),
                start,
                self.data.priors.get(player_id),
                self.data.projections.get(player_id),
            )
        return self._lines[key]

    def dispersion(self, player_id: int, start: int) -> PlayerDispersion:
        """Game-to-game spread from his most recent games before the week, as the tool does."""
        key = (player_id, start)
        if key not in self._dispersion:
            games = self.data.games.get(player_id, {})
            before = [games[p] for p in sorted(games, reverse=True) if p < start]
            played = [g for g in before if g is not None][:GAME_LOG_GAMES]
            self._dispersion[key] = dispersion_from_logs(played)
        return self._dispersion[key]

    def factor(self, player_id: int, start: int) -> float:
        """The share of a scheduled game this player is counted for in a week starting `start`.

        The same for everyone here; a subclass can make it depend on the player (research).
        """
        return self.games_factor

    def _piece(self, basis: str, week: PlayerWeek, start: int) -> _Piece:
        key = (basis, week.player_id, week.periods, start)
        cached = self._pieces.get(key)
        if cached is not None:
            return cached
        games = self.data.games.get(week.player_id, {})
        scheduled = [p for p in week.periods if p in games]
        played = sum(1 for p in scheduled if games[p] is not None)
        line = self.line(basis, week.player_id, start)
        factor = self.factor(week.player_id, start)
        counted = len(scheduled) * factor
        totals: Line = {}
        variance: Line = {}
        played_line: Line = {}
        loads: dict[str, ShootingLoad] = {}
        if line is not None and scheduled:
            spread = self.dispersion(week.player_id, start)
            for name in SUMMED:
                per_game = line.per_game.get(name, 0.0)
                totals[name] = per_game * counted
                played_line[name] = per_game * played
                variance[name] = total_variance(
                    per_game,
                    dispersion_ratio(spread, name),
                    counted,
                    factor,
                    line.sample,
                )
            for category, (made, attempted) in PERCENTAGES.items():
                if line.per_game.get(attempted, 0.0) > 0:
                    loads[category] = ShootingLoad(
                        made=totals[made],
                        attempted=totals[attempted],
                        attempt_variance=variance[attempted],
                        games=counted,
                        sample_games=line.sample,
                    )
        piece = _Piece(
            scheduled=len(scheduled),
            played=played,
            totals=totals,
            variance=variance,
            loads=loads,
            played_line=played_line,
            fallback=bool(scheduled) and line is not None and line.source != basis,
            missing=bool(scheduled) and line is None,
        )
        self._pieces[key] = piece
        return piece

    def forecast(self, basis: str, side: Sequence[PlayerWeek], start: int) -> Forecast:
        out = Forecast()
        for week in side:
            piece = self._piece(basis, week, start)
            if not piece.scheduled:
                continue
            out.player_weeks += 1
            out.fallbacks += piece.fallback
            out.missing += piece.missing
            for name, value in piece.totals.items():
                out.totals[name] = out.totals.get(name, 0.0) + value
                out.variance[name] = out.variance.get(name, 0.0) + piece.variance[name]
                out.played_line[name] = out.played_line.get(name, 0.0) + piece.played_line[name]
            for category, load in piece.loads.items():
                out.loads.setdefault(category, []).append(load)
        return out

    def actual(self, side: Sequence[PlayerWeek]) -> Actual:
        totals: Line = {}
        scheduled = played = 0
        for week in side:
            games = self.data.games.get(week.player_id, {})
            for period in week.periods:
                if period not in games:
                    continue
                scheduled += 1
                box = games[period]
                if box is None:
                    continue
                played += 1
                for name in SUMMED:
                    totals[name] = totals.get(name, 0.0) + float(box.get(name) or 0.0)
        return Actual(totals=totals, scheduled=scheduled, played=played)


def _decided(a: float | None, b: float | None, sign: float, epsilon: float) -> str:
    if a is None or b is None:
        return "tie"
    lead = sign * (a - b)
    return "win" if lead > epsilon else "loss" if lead < -epsilon else "tie"


@dataclass
class Comparison:
    """One matchup on one basis: the projected call and the real result per category."""

    outcomes: list[CategoryOutcome]
    projected: list[str]  # win / loss / tie for the first team, per category
    actual: list[str]


def compare(
    categories: Sequence[str],
    lower_wins: set[str],
    forecast_a: Forecast,
    forecast_b: Forecast,
    actual_a: Actual,
    actual_b: Actual,
) -> Comparison:
    """Project one matchup the way analyze_matchup does before a week, and score it."""
    outcomes: list[CategoryOutcome] = []
    projected: list[str] = []
    actual: list[str] = []
    for category in categories:
        is_pct = category in PERCENTAGES
        sign = -1.0 if category in lower_wins else 1.0
        a, b = forecast_a.value(category), forecast_b.value(category)
        call = _decided(a, b, sign, 0.002 if is_pct else 0.1)
        lead = sign * ((a or 0.0) - (b or 0.0)) if a is not None and b is not None else 0.0
        sd = math.hypot(forecast_a.sd(category), forecast_b.sd(category))
        outcomes.append(category_outcome(lead, sd, 0.0 if is_pct else COUNTING_TIE_BAND, call))
        projected.append(call)
        actual.append(
            _decided(
                category_value(category, actual_a.totals),
                category_value(category, actual_b.totals),
                sign,
                1e-9,
            )
        )
    return Comparison(outcomes=outcomes, projected=projected, actual=actual)


# ----------------------------------------------------------------------------- tallies
@dataclass
class _CategoryTally:
    calls: int = 0
    correct: int = 0
    projected: float = 0.0
    actual: float = 0.0
    played_line: float = 0.0
    pct_error: float = 0.0
    sides: int = 0
    covered: int = 0
    ranged: int = 0


@dataclass
class _Tally:
    """Running totals for one basis in one universe."""

    by_week: dict[int, list[int]] = field(default_factory=dict)  # period -> [correct, calls]
    actual_ties: int = 0
    projected_ties: int = 0
    brier: float = 0.0
    bins: list[list[float]] = field(default_factory=lambda: [[0, 0.0, 0.0] for _ in _BINS])
    matchups: int = 0
    winners: int = 0
    winners_called: int = 0
    matchup_brier: float = 0.0
    win_error: float = 0.0
    player_weeks: int = 0
    fallbacks: int = 0
    missing: int = 0
    categories: dict[str, _CategoryTally] = field(default_factory=dict)

    def add_matchup(self, period: int, categories: Sequence[str], result: Comparison) -> None:
        week = self.by_week.setdefault(period, [0, 0])
        for category, outcome, call, real in zip(
            categories, result.outcomes, result.projected, result.actual, strict=True
        ):
            if real == "tie":
                self.actual_ties += 1
                continue
            if call == "tie":
                self.projected_ties += 1
                continue
            hit = call == real
            tally = self.categories.setdefault(category, _CategoryTally())
            tally.calls += 1
            tally.correct += hit
            week[0] += hit
            week[1] += 1
            decided = outcome.win + outcome.loss
            favourite = max(outcome.win, outcome.loss) / decided if decided > 0 else 0.5
            self.brier += (favourite - hit) ** 2
            for i, (low, high) in enumerate(_BINS):
                if low <= favourite < high or (high == 1.0 and favourite >= 1.0):
                    self.bins[i][0] += 1
                    self.bins[i][1] += favourite
                    self.bins[i][2] += hit
                    break
        odds = matchup_odds(result.outcomes)
        wins, losses = result.actual.count("win"), result.actual.count("loss")
        self.matchups += 1
        self.win_error += abs(odds.expected_wins - wins)
        if wins != losses and odds.win != odds.loss:
            favourite = max(odds.win, odds.loss) / (odds.win + odds.loss)
            hit = (odds.win > odds.loss) == (wins > losses)
            self.winners_called += 1
            self.winners += hit
            self.matchup_brier += (favourite - hit) ** 2

    def add_side(self, categories: Sequence[str], forecast: Forecast, actual: Actual) -> None:
        self.player_weeks += forecast.player_weeks
        self.fallbacks += forecast.fallbacks
        self.missing += forecast.missing
        for category in categories:
            tally = self.categories.setdefault(category, _CategoryTally())
            projected = forecast.value(category)
            real = category_value(category, actual.totals)
            if projected is None or real is None:
                continue
            tally.sides += 1
            if category in PERCENTAGES:
                tally.pct_error += real - projected
            else:
                tally.projected += projected
                tally.actual += real
                tally.played_line += forecast.played_line.get(category, 0.0)
            sd = forecast.sd(category)
            if sd > 0:
                tally.ranged += 1
                tally.covered += abs(real - projected) <= _Z * sd


def _share(part: float, whole: float, digits: int = 3) -> float | None:
    return round(part / whole, digits) if whole else None


def _resampled(
    weeks: Sequence[int], value: Any, rng: random.Random, rounds: int = BOOTSTRAP_ROUNDS
) -> list[float] | None:
    """5th and 95th percentile of `value(weeks)` over resamples of whole weeks."""
    if len(weeks) < 2:
        return None
    draws: list[float] = []
    for _ in range(rounds):
        got = value([rng.choice(weeks) for _ in weeks])
        if got is not None:
            draws.append(got)
    if len(draws) < 20:
        return None
    draws.sort()
    return [round(draws[int(0.05 * len(draws))], 3), round(draws[int(0.95 * len(draws)) - 1], 3)]


def _basis_result(
    basis: str,
    tally: _Tally,
    reference: _Tally | None,
    categories: Sequence[str],
    rng: random.Random,
) -> BacktestBasis:
    weeks = sorted(tally.by_week)
    calls = sum(n for _, n in tally.by_week.values())
    correct = sum(c for c, _ in tally.by_week.values())

    def accuracy(sample: Sequence[int], source: _Tally = tally) -> float | None:
        n = sum(source.by_week.get(w, [0, 0])[1] for w in sample)
        return sum(source.by_week.get(w, [0, 0])[0] for w in sample) / n if n else None

    versus = versus_range = None
    if reference is not None and reference is not tally:

        def difference(sample: Sequence[int]) -> float | None:
            mine, theirs = accuracy(sample), accuracy(sample, reference)
            return None if mine is None or theirs is None else mine - theirs

        gap = difference(weeks)
        versus = None if gap is None else round(gap, 3)
        versus_range = _resampled(weeks, difference, rng)

    ranged = sum(t.ranged for t in tally.categories.values())
    rows: list[BacktestCategory] = []
    for category in categories:
        t = tally.categories.get(category, _CategoryTally())
        is_pct = category in PERCENTAGES
        rows.append(
            BacktestCategory(
                category=category,
                calls=t.calls,
                correct=t.correct,
                accuracy=_share(t.correct, t.calls),
                actualOverProjected=None if is_pct else _share(t.actual, t.projected),
                meanPercentageError=(
                    round(100 * t.pct_error / t.sides, 2) if is_pct and t.sides else None
                ),
                perGameActualOverLine=None if is_pct else _share(t.actual, t.played_line),
                intervalCoverage=_share(t.covered, t.ranged),
            )
        )
    return BacktestBasis(
        basis=basis,
        description=BASIS_DESCRIPTIONS[basis],
        hindsight=basis in HINDSIGHT_BASES,
        categoryCalls=calls,
        categoryCallsCorrect=correct,
        categoryAccuracy=_share(correct, calls),
        accuracyRange=_resampled(weeks, accuracy, rng),
        accuracyVsSeason=versus,
        accuracyVsSeasonRange=versus_range,
        actualTies=tally.actual_ties,
        projectedTies=tally.projected_ties,
        brierScore=_share(tally.brier, calls, 4),
        calibration=[
            BacktestCalibrationBin(
                probabilityRange=f"{round(low * 100)}-{round(high * 100)}%",
                calls=int(n),
                meanProbability=round(total / n, 3),
                observed=round(hits / n, 3),
            )
            for (low, high), (n, total, hits) in zip(_BINS, tally.bins, strict=True)
            if n
        ],
        matchups=tally.matchups,
        matchupWinnersCorrect=tally.winners,
        matchupAccuracy=_share(tally.winners, tally.winners_called),
        matchupBrierScore=_share(tally.matchup_brier, tally.winners_called, 4),
        meanAbsCategoryWinError=_share(tally.win_error, tally.matchups, 2),
        intervalCoverage=_share(sum(t.covered for t in tally.categories.values()), ranged),
        playerWeeks=tally.player_weeks,
        playerWeeksOnFallback=tally.fallbacks,
        playerWeeksWithoutLine=tally.missing,
        categories=rows,
    )


# --------------------------------------------------------------------------- universes
Sides = dict[int, list[PlayerWeek]]


def _league_sides(data: BacktestData, period: int) -> Sides:
    return {
        team: [PlayerWeek(pid, tuple(sorted(days))) for pid, days in sorted(players.items())]
        for team, players in sorted(data.lineups.get(period, {}).items())
    }


def _rounds(
    universe: str, data: BacktestData, period: int, reshuffles: int, rng: random.Random
) -> Iterator[tuple[Sides, list[tuple[int, int]]]]:
    """The teams and pairings one universe makes of one matchup period."""
    sides = _league_sides(data, period)
    if universe == "league":
        pairs = [(a, b) for a, b in data.matchups.get(period, []) if a in sides and b in sides]
        if pairs:
            yield sides, pairs
    elif universe == "allPlay":
        if len(sides) > 1:
            yield sides, list(itertools.combinations(sorted(sides), 2))
    elif universe == "shuffled":
        pool = [week for side in sides.values() for week in side if week.periods]
        teams = len(sides)
        if teams < 2 or len(pool) < teams:
            return
        size = len(pool) // teams
        for _ in range(reshuffles):
            dealt = pool[:]
            rng.shuffle(dealt)
            made = {i + 1: dealt[i * size : (i + 1) * size] for i in range(teams)}
            yield made, list(itertools.combinations(sorted(made), 2))
    else:
        raise ValueError(f"Invalid universe: {universe}. Must be one of {list(UNIVERSES)}")


def _day(data: BacktestData, period: int) -> str:
    return (date.fromisoformat(data.firstDay) + timedelta(days=period - 1)).isoformat()


def reconcile(data: BacktestData, engine: Engine) -> str | None:
    """Box-score sums for each real team-week against ESPN's own matchup score."""
    checked = matched = 0
    worst: list[tuple[float, str]] = []
    for period, teams in data.official.items():
        sides = _league_sides(data, period)
        for team, score in teams.items():
            if team not in sides:
                continue
            totals = engine.actual(sides[team]).totals
            for name in SUMMED:
                if name not in score:
                    continue
                checked += 1
                gap = float(score[name]) - totals.get(name, 0.0)
                if abs(gap) < 0.05:
                    matched += 1
                else:
                    worst.append((abs(gap), f"period {period} team {team} {name} {gap:+g}"))
    if not checked:
        return None
    text = (
        f"Box scores on started days match ESPN's matchup score for {matched} of {checked} "
        "team-week stats."
    )
    if worst:
        worst.sort(reverse=True)
        text += (
            " Largest gaps (ESPN's score minus box scores): "
            + "; ".join(item for _, item in worst[:5])
            + ". A gap means a stat correction or a lineup this could not see."
        )
    return text


def run_backtest(
    data: BacktestData,
    bases: Sequence[str] | None = None,
    universes: Sequence[str] | None = None,
    matchup_periods: Sequence[int] | None = None,
    games_factor: float = GAME_PLAYED_RATE,
    reshuffles: int = 10,
    seed: int = 0,
    engine: Engine | None = None,
) -> BacktestReport:
    """Score every basis over every finished matchup period in `data`.

    Args:
        data: Game logs, lineups and matchups (see BacktestData)
        bases: Bases to test (default: all, leaving out the hindsight ones when `data` has
            no ESPN projections)
        universes: "league", "allPlay", "shuffled" (default: all that have matchups)
        matchup_periods: Limit to these matchup periods (default: every one in data.windows)
        games_factor: Count each scheduled game as this share of a game, played with that
            probability. Defaults to GAME_PLAYED_RATE, what analyze_matchup uses for a
            player who is not ruled out; 1.0 is the tool as it was before that rate existed
        reshuffles: How many times to deal each week's players into hypothetical teams
        seed: Seed for the shuffles and the resampling, so a run can be repeated exactly
        engine: An Engine (or subclass) built on `data` to use instead of the default one,
            for testing a different way of counting games; games_factor is then ignored
    """
    chosen = list(bases) if bases is not None else list(BASES)
    for basis in chosen:
        if basis not in BASES:
            raise ValueError(f"Invalid basis: {basis}. Must be one of {list(BASES)}")
    notes: list[str] = list(data.notes)
    if bases is None and not data.projections:
        chosen = [b for b in chosen if b not in HINDSIGHT_BASES]
    if bases is None and not data.priors:
        chosen = [b for b in chosen if b not in ("prior_season", "season_shrunk")]
    if REFERENCE_BASIS not in chosen:
        chosen.insert(0, REFERENCE_BASIS)
    wanted = list(universes) if universes is not None else list(UNIVERSES)
    for universe in wanted:
        if universe not in UNIVERSES:
            raise ValueError(f"Invalid universe: {universe}. Must be one of {list(UNIVERSES)}")
    if reshuffles < 1:
        raise ValueError("reshuffles must be at least 1")
    periods = sorted(data.windows if matchup_periods is None else matchup_periods)
    unknown = [p for p in periods if p not in data.windows]
    if unknown:
        raise ValueError(
            f"No finished matchup period {unknown} in the data; it has {sorted(data.windows)}"
        )

    if engine is None:
        engine = Engine(data, games_factor)
    categories = list(data.categories)
    lower = set(data.lowerWins)
    out: list[BacktestUniverse] = []
    for universe in wanted:
        rng = random.Random(f"{seed}:{universe}")
        tallies = {basis: _Tally() for basis in chosen}
        weeks: list[BacktestWeek] = []
        matchups = team_weeks = scheduled = played = 0
        for period in periods:
            start, end = data.windows[period]
            week_matchups = week_scheduled = week_played = 0
            for sides, pairs in _rounds(universe, data, period, reshuffles, rng):
                actuals = {team: engine.actual(side) for team, side in sides.items()}
                in_play = sorted({team for pair in pairs for team in pair})
                week_matchups += len(pairs)
                team_weeks += len(in_play)
                week_scheduled += sum(actuals[t].scheduled for t in in_play)
                week_played += sum(actuals[t].played for t in in_play)
                for basis in chosen:
                    forecasts = {t: engine.forecast(basis, sides[t], start) for t in in_play}
                    for team in in_play:
                        tallies[basis].add_side(categories, forecasts[team], actuals[team])
                    for a, b in pairs:
                        tallies[basis].add_matchup(
                            period,
                            categories,
                            compare(
                                categories,
                                lower,
                                forecasts[a],
                                forecasts[b],
                                actuals[a],
                                actuals[b],
                            ),
                        )
            if not week_matchups:
                continue
            matchups += week_matchups
            scheduled += week_scheduled
            played += week_played
            weeks.append(
                BacktestWeek(
                    matchupPeriod=period,
                    window=[_day(data, start), _day(data, end)],
                    matchups=week_matchups,
                    gamesScheduled=week_scheduled,
                    gamesPlayed=week_played,
                    categoryAccuracy={
                        basis: _share(*tallies[basis].by_week.get(period, [0, 0]))
                        for basis in chosen
                    },
                )
            )
        if not matchups:
            continue
        out.append(
            BacktestUniverse(
                name=universe,
                description=UNIVERSE_DESCRIPTIONS[universe],
                matchups=matchups,
                teamWeeks=team_weeks,
                gamesScheduled=scheduled,
                gamesPlayed=played,
                gamesPlayedRate=_share(played, scheduled),
                bases=[
                    _basis_result(basis, tallies[basis], tallies[REFERENCE_BASIS], categories, rng)
                    for basis in chosen
                ],
                weeks=weeks,
            )
        )

    if not out:
        notes.append("No finished matchup period with lineups to test.")
    if any(b in HINDSIGHT_BASES for b in chosen):
        notes.append(
            "projections and blend use ESPN's projection as it stands today, so they had "
            "information the tool did not have at the time. Read them as an upper limit, "
            "not as a fair comparison with the other bases."
        )
    if data.source == "pool":
        notes.append(
            "Hypothetical league: the teams are random draws from the most-played NBA "
            "players who had played recently, started every day of each week. No manager "
            "chose them, so players who were hurt going into a week are screened out only "
            "by that recent-game rule."
        )
    first = min((data.windows[p][0] for p in periods), default=0)
    if first == 1:
        notes.append(
            "The first matchup period has no games before it: every basis falls back to "
            "last season's average there (see playerWeeksOnFallback), and rookies have no "
            "line at all."
        )
    return BacktestReport(
        season=data.season,
        source=data.source,
        matchupPeriods=[w.matchupPeriod for w in out[0].weeks] if out else [],
        categories=categories,
        gamesFactor=games_factor,
        universes=out,
        reconciliation=reconcile(data, engine),
        notes=notes,
        method=METHOD,
    )


# -------------------------------------------------------------------------- collection
LINEUP_CONCURRENCY = 4  # days of stored lineups fetched at once; each response is large


def _add_players(data: BacktestData, players: dict[int, dict[str, Any]]) -> None:
    for pid, info in players.items():
        data.games[pid] = dict(info.get("games") or {})
        data.names[pid] = str(info.get("name") or pid)
        if info.get("projection"):
            data.projections[pid] = dict(info["projection"])
        if info.get("prior"):
            data.priors[pid] = dict(info["prior"])


async def collect_league_data(
    client: ESPNFantasyBasketballClient, matchup_periods: Sequence[int] | None = None
) -> BacktestData:
    """Fetch every team's stored lineups, the real pairings and the players' game logs.

    One ESPN request per day of each finished matchup period, plus one per 50 players, so
    a full season to date is on the order of a hundred requests. Read-only.

    Args:
        client: A client for the league
        matchup_periods: Only these matchup periods (default: every finished one)

    Raises:
        ValueError: When the league's calendar cannot be worked out
    """
    settings = await client.get_league_settings()
    anchor = await client._scoring_period_anchor(settings)
    if anchor is None:
        raise ValueError("Could not work out which calendar day ESPN's scoring periods are")
    latest_period, latest_day = anchor
    first_day = latest_day - timedelta(days=latest_period - 1)

    windows: dict[int, tuple[int, int]] = {}
    for period in range(1, settings.status.currentMatchupPeriod + 1):
        if matchup_periods is not None and period not in matchup_periods:
            continue
        window = await client.get_matchup_period_dates(period, settings)
        # The last day stays open until ESPN moves on to the next scoring period
        if window is None or window[1] >= latest_day:
            continue
        first = (window[0] - first_day).days + 1
        windows[period] = (max(first, 1), (window[1] - first_day).days + 1)

    stat_mapping = client._get_stat_id_mapping()
    scored = [
        n for i in sorted(client._get_scoring_stat_ids(settings)) if (n := stat_mapping.get(str(i)))
    ]
    usable = [n for n in scored if n in SUMMED or n in PERCENTAGES]
    lower = {
        name
        for item in settings.scoringSettings.scoringItems or []
        if item.isReverseItem and (name := stat_mapping.get(str(item.statId)))
    } | {"turnovers"}
    data = BacktestData(
        season=client.year,
        firstDay=first_day.isoformat(),
        windows=windows,
        categories=usable,
        lowerWins=sorted(lower & set(usable)),
        games={},
    )
    skipped = [n for n in scored if n not in usable]
    if skipped:
        data.notes.append(
            "Scoring categories left out because they cannot be rebuilt from the box-score "
            "stats this uses: " + ", ".join(skipped)
        )

    days = sorted({p for first, last in windows.values() for p in range(first, last + 1)})
    stored: dict[int, dict[int, dict[int, int]]] = {}
    for i in range(0, len(days), LINEUP_CONCURRENCY):
        chunk = days[i : i + LINEUP_CONCURRENCY]
        fetched = await asyncio.gather(*(client.get_lineups(p) for p in chunk))
        stored.update(zip(chunk, fetched, strict=True))

    for period, (first, last) in windows.items():
        started: dict[int, dict[int, list[int]]] = {}
        for day in range(first, last + 1):
            for team, slots in stored.get(day, {}).items():
                for pid, slot in slots.items():
                    if slot not in _BENCH_SLOTS:
                        started.setdefault(team, {}).setdefault(pid, []).append(day)
        data.lineups[period] = started
        pairs: list[tuple[int, int]] = []
        scores: dict[int, Line] = {}
        for matchup in await client.get_matchups(period):
            sides = [s for s in (matchup.home, matchup.away) if s is not None and s.teamId]
            for side in sides:
                merged = {**(side.componentStats or {}), **(side.categoryScores or {})}
                score = {n: float(merged[n]) for n in SUMMED if n in merged}
                if score and side.teamId:
                    scores[side.teamId] = score
            if len(sides) == 2 and sides[0].teamId and sides[1].teamId:
                pairs.append((sides[0].teamId, sides[1].teamId))
        data.matchups[period] = pairs
        data.official[period] = scores

    player_ids = sorted(
        {pid for teams in data.lineups.values() for t in teams.values() for pid in t}
    )
    if player_ids:
        _add_players(data, await client.get_season_games(player_ids=player_ids))
    return data


def pool_data(
    season: int,
    first_day: date,
    players: dict[int, dict[str, Any]],
    categories: Sequence[str] | None = None,
    lower_wins: Sequence[str] = (),
    teams: int = 10,
    team_size: int = 10,
    recent_games: int = 3,
    seed: int = 0,
) -> BacktestData:
    """A league that never existed, built from NBA players' game logs alone.

    Weeks run Monday to Sunday (the first from opening day). Each week the pool is the
    `teams x team_size` players with the most minutes so far this season who played in at
    least one of their NBA team's last `recent_games` games: both are things a manager
    could see before the week. They are dealt at random into teams and started every day.
    Weeks without enough such players (the first one) are left out.

    Args:
        season: ESPN season ID
        first_day: Calendar day of scoring period 1
        players: client.get_season_games output
        categories: Scoring categories (default: points, rebounds, assists, steals, blocks,
            threes, FG%, FT%)
        lower_wins: Categories where the lower total wins (e.g. turnovers)
        teams / team_size: Shape of the hypothetical league
        recent_games: How recently a player must have appeared to be startable
        seed: Seed for dealing the teams
    """
    if teams < 2 or team_size < 1 or recent_games < 1:
        raise ValueError("teams must be at least 2, team_size and recent_games at least 1")
    data = BacktestData(
        season=season,
        source="pool",
        firstDay=first_day.isoformat(),
        windows={},
        categories=list(categories or DEFAULT_CATEGORIES),
        lowerWins=list(lower_wins),
        games={},
    )
    _add_players(data, players)
    latest = max((p for games in data.games.values() for p in games), default=0)
    rng = random.Random(f"{seed}:pool")
    start, number = 1, 1
    while True:
        # Monday is weekday 0: the week ends on the next Sunday
        day = first_day + timedelta(days=start - 1)
        end = start + (6 - day.weekday())
        if end >= latest:
            break
        ranked: list[tuple[float, int]] = []
        for pid, games in data.games.items():
            before = [games[p] for p in sorted(games) if p < start]
            if not any(g is not None for g in before[-recent_games:]):
                continue
            minutes = sum(g.get("minutes") or 0.0 for g in before if g is not None)
            ranked.append((minutes, pid))
        ranked.sort(reverse=True)
        chosen = [pid for _, pid in ranked[: teams * team_size]]
        if len(chosen) == teams * team_size:
            rng.shuffle(chosen)
            days = list(range(start, end + 1))
            data.windows[number] = (start, end)
            data.lineups[number] = {
                t + 1: dict.fromkeys(chosen[t * team_size : (t + 1) * team_size], days)
                for t in range(teams)
            }
        start, number = end + 1, number + 1
    return data


async def collect_pool_data(
    client: ESPNFantasyBasketballClient,
    pool: int = 300,
    today: date | None = None,
    **league: Any,
) -> BacktestData:
    """Fetch the most-owned players' game logs from ESPN's public data and build pool_data.

    Needs no league and no login. `league` is passed to pool_data (categories, teams, ...).

    Raises:
        ValueError: When ESPN does not say which scoring period today is
    """
    current = await client.get_current_scoring_period()
    if current is None:
        raise ValueError("ESPN did not say which scoring period today is")
    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    players = await client.get_season_games(top_owned=pool, league_defaults=True)
    return pool_data(client.year, today - timedelta(days=current - 1), players, **league)
