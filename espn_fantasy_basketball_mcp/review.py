"""What actually happened in a matchup period, player by player, against what was expected.

A projection is per-game averages times scheduled games. When it misses, the useful question
is where: a player who sat out games, players who played but fell short of their line, or a
lineup that differed from the one projected. This module rebuilds a matchup period from the
lineup ESPN has on record for each day and each player's box score for that day, and sets it
beside what the per-game numbers expected for the same lineup.

``build_review`` is pure arithmetic over plain inputs; ``review_matchup`` fetches them.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from .analysis import BASES, BASIS_DESCRIPTIONS, fetch_stats, line_for
from .constants import DEFAULT_BASIS, LINEUP_SLOT_NAMES, SLOT_BENCH, SLOT_IR
from .models import (
    Matchup,
    MatchupReview,
    MatchupTeam,
    PlayerStats,
    ReviewCategory,
    ReviewPlayer,
    ReviewTeam,
    RosterEntry,
)

if TYPE_CHECKING:
    from .client import ESPNFantasyBasketballClient

# Box-score stats that add up; percentages are derived from the made/attempted pairs
SUMMED = (
    "points",
    "rebounds",
    "assists",
    "steals",
    "blocks",
    "threePointMade",
    "turnovers",
    "fieldGoalsMade",
    "fieldGoalsAttempted",
    "freeThrowsMade",
    "freeThrowsAttempted",
)
PERCENTAGES = {
    "fieldGoalPercentage": ("fieldGoalsMade", "fieldGoalsAttempted"),
    "freeThrowPercentage": ("freeThrowsMade", "freeThrowsAttempted"),
}
_BENCH_SLOTS = (SLOT_BENCH, SLOT_IR)
_SLOT_NAMES = dict(LINEUP_SLOT_NAMES)


@dataclass
class TeamDays:
    """One team's lineup by day: scoring period -> that day's roster entries."""

    team_id: int
    team_name: str | None
    rosters: dict[int, list[RosterEntry]]


def _add(total: dict[str, float], line: dict[str, float], scale: float = 1.0) -> None:
    for name in SUMMED:
        total[name] = total.get(name, 0.0) + (line.get(name) or 0.0) * scale


def _rounded(total: dict[str, float]) -> dict[str, float]:
    return {name: round(value, 1) for name, value in total.items()}


def _per_game(stats: PlayerStats | None) -> dict[str, float]:
    if stats is None:
        return {}
    return {n: float(v) for n in SUMMED if (v := getattr(stats, n, None)) is not None}


def category_value(category: str, totals: dict[str, float]) -> float | None:
    """A category's value from summed stats: a total, or made/attempted for a percentage."""
    if category in PERCENTAGES:
        made, attempted = PERCENTAGES[category]
        tries = totals.get(attempted) or 0.0
        return round((totals.get(made) or 0.0) / tries, 4) if tries else None
    value = totals.get(category)
    return None if value is None else round(value, 1)


def _result(yours: float | None, theirs: float | None, lower_wins: bool) -> str:
    if yours is None or theirs is None or yours == theirs:
        return "tie"
    return "win" if (yours < theirs) == lower_wins else "loss"


def _record(results: list[str]) -> str:
    return f"{results.count('win')}-{results.count('loss')}-{results.count('tie')}"


TEAM_CHANGE_NOTE = (
    "Played on days his current NBA team had no game, so he was on another team for part of "
    "this stretch. Up to his last game for that team only the games he played count as "
    "scheduled; any he missed for it cannot be seen."
)


def _scheduled_periods(played: list[int], on_schedule: set[int], elsewhere: list[int]) -> set[int]:
    """The days a starter was scheduled to play.

    `on_schedule` are his starting days on which his current NBA team played, `played` the
    starting days he has a box score for, `elsewhere` every day (in the window or after it) he
    played although that team had no game: games for another team, before a trade. The
    current team's schedule says nothing about him until his last such game, so before it
    only the games he played count. Counting both, as this did, gave a traded player up to
    seven "scheduled" games in a week and charged the difference as games missed.
    """
    if not elsewhere:
        return on_schedule | set(played)
    joined_after = max(elsewhere)
    return set(played) | {p for p in on_schedule if p > joined_after}


def _review_team(
    team: TeamDays,
    period_dates: dict[int, date],
    logs: dict[int, dict[int, dict[str, float]]],
    game_dates: dict[int, set[date]],
    lines: dict[int, PlayerStats | None],
    side: MatchupTeam | None,
    schedule_through: date | None = None,
) -> tuple[ReviewTeam, dict[str, float], dict[str, float]]:
    """One side's review, plus its games effect and performance effect per summed stat.

    `game_dates` is each player's CURRENT NBA team's schedule, known through
    `schedule_through` (the end of the window when not given). A game he played on a day that
    team had none was played for another team, before a trade; see `_scheduled_periods`.
    """
    first_period = min(period_dates)
    judged_through = schedule_through or max(period_dates.values())

    def day_of(period: int) -> date:
        return period_dates[first_period] + timedelta(days=period - first_period)

    order: list[int] = []
    names: dict[int, str] = {}
    slots: dict[int, Counter[str]] = {}
    dropped: set[int] = set()
    started: dict[int, list[int]] = {}
    benched: dict[int, list[int]] = {}
    for period in sorted(team.rosters):
        for entry in team.rosters[period]:
            pid = entry.playerId
            if pid not in names:
                order.append(pid)
                names[pid] = entry.playerPoolEntry.player.fullName
            slot = entry.lineupSlotName or _SLOT_NAMES.get(entry.lineupSlotId, "?")
            slots.setdefault(pid, Counter())[slot] += 1
            if entry.droppedStillInLineup:
                dropped.add(pid)
            bucket = benched if entry.lineupSlotId in _BENCH_SLOTS else started
            bucket.setdefault(pid, []).append(period)

    team_actual: dict[str, float] = {}
    team_expected: dict[str, float] = {}
    games_effect: dict[str, float] = {}
    performance_effect: dict[str, float] = {}
    players: list[ReviewPlayer] = []
    scheduled_total = played_total = 0
    for pid in order:
        player_logs = logs.get(pid, {})
        per_game = _per_game(lines.get(pid))
        start_days = started.get(pid, [])
        played = [p for p in start_days if p in player_logs]
        team_days = game_dates.get(pid, set())
        # Games played, from the window on, on days his current NBA team had no game
        elsewhere = [
            p
            for p in player_logs
            if p >= first_period and day_of(p) <= judged_through and day_of(p) not in team_days
        ]
        scheduled = len(
            _scheduled_periods(
                played, {p for p in start_days if period_dates[p] in team_days}, elsewhere
            )
        )
        changed_teams = bool(elsewhere and team_days)
        actual: dict[str, float] = {}
        for period in played:
            _add(actual, player_logs[period])
        expected: dict[str, float] = {}
        _add(expected, per_game, scheduled)
        _add(team_actual, actual)
        _add(team_expected, expected)
        _add(games_effect, per_game, len(played) - scheduled)
        for name in SUMMED:
            performance_effect[name] = performance_effect.get(name, 0.0) + (
                actual.get(name, 0.0) - (per_game.get(name) or 0.0) * len(played)
            )
        scheduled_total += scheduled
        played_total += len(played)

        bench_played = [p for p in benched.get(pid, []) if p in player_logs]
        bench_actual: dict[str, float] = {}
        for period in bench_played:
            _add(bench_actual, player_logs[period])
        players.append(
            ReviewPlayer(
                playerId=pid,
                playerName=names[pid],
                slots=", ".join(f"{slot} x{n}" for slot, n in sorted(slots[pid].items())),
                gamesScheduled=scheduled,
                gamesPlayed=len(played),
                gamesMissed=scheduled - len(played),
                actual=_rounded(actual) if played else None,
                expected=_rounded(expected) if scheduled and per_game else None,
                perGame=per_game or None,
                pointsVsExpected=(
                    round(actual.get("points", 0.0) - expected.get("points", 0.0), 1)
                    if scheduled and per_game
                    else None
                ),
                benchGamesPlayed=len(bench_played) or None,
                benchActual=_rounded(bench_actual) if bench_played else None,
                droppedStillInLineup=True if pid in dropped else None,
                scheduleNote=TEAM_CHANGE_NOTE if changed_teams else None,
            )
        )

    reported: dict[str, float] | None = None
    unreconciled: dict[str, float] | None = None
    if side is not None and (side.categoryScores or side.componentStats):
        merged = {**(side.componentStats or {}), **(side.categoryScores or {})}
        reported = {n: round(float(merged[n]), 1) for n in SUMMED if n in merged}
        unreconciled = {
            n: round(v - team_actual.get(n, 0.0), 1)
            for n, v in reported.items()
            if abs(v - team_actual.get(n, 0.0)) >= 0.05
        }
    review = ReviewTeam(
        teamId=team.team_id,
        teamName=team.team_name,
        gamesScheduled=scheduled_total,
        gamesPlayed=played_total,
        gamesMissed=scheduled_total - played_total,
        actual=_rounded(team_actual),
        expected=_rounded(team_expected),
        scoreReported=reported,
        scoreSource=side.scoreSource if side is not None else None,
        unreconciled=unreconciled,
        players=players,
    )
    return review, games_effect, performance_effect


def build_review(
    *,
    matchup_period: int,
    window: tuple[date, date],
    period_dates: dict[int, date],
    complete: bool,
    basis: str,
    yours: TeamDays,
    theirs: TeamDays,
    logs: dict[int, dict[int, dict[str, float]]],
    game_dates: dict[int, set[date]],
    lines: dict[int, PlayerStats | None],
    categories: list[str],
    lower_wins: set[str],
    your_side: MatchupTeam | None = None,
    their_side: MatchupTeam | None = None,
    schedule_through: date | None = None,
) -> MatchupReview:
    """Actual against expected for both teams of one matchup period.

    Args:
        matchup_period: The matchup period reviewed
        window: Its first and last day
        period_dates: scoring period -> calendar day, for every day reviewed
        complete: Whether every day of the window is reviewed and final
        basis: Name of the per-game basis ``lines`` are on
        yours / theirs: Each team's lineup by day
        logs: playerId -> {scoring period -> box-score line}
        game_dates: playerId -> days his current NBA team played, from the window's first
            day through schedule_through
        schedule_through: The last day game_dates covers (default: the last day reviewed)
        lines: playerId -> per-game line on the basis (None when ESPN has none)
        categories: The league's scoring categories, in display order
        lower_wins: Categories where the lower total wins (turnovers)
        your_side / their_side: ESPN's matchup score for each team, to reconcile against
    """
    you, your_games, your_perf = _review_team(
        yours, period_dates, logs, game_dates, lines, your_side, schedule_through
    )
    opp, opp_games, opp_perf = _review_team(
        theirs, period_dates, logs, game_dates, lines, their_side, schedule_through
    )

    rows: list[ReviewCategory] = []
    for category in categories:
        lower = category in lower_wins
        actual = _result(
            category_value(category, you.actual), category_value(category, opp.actual), lower
        )
        expected = _result(
            category_value(category, you.expected), category_value(category, opp.expected), lower
        )
        counting = category not in PERCENTAGES
        rows.append(
            ReviewCategory(
                category=category,
                lowerIsBetter=lower,
                yourActual=category_value(category, you.actual),
                opponentActual=category_value(category, opp.actual),
                yourExpected=category_value(category, you.expected),
                opponentExpected=category_value(category, opp.expected),
                actualResult=actual,
                expectedResult=expected,
                asExpected=actual == expected,
                yourGamesEffect=round(your_games.get(category, 0.0), 1) if counting else None,
                yourPerformanceEffect=round(your_perf.get(category, 0.0), 1) if counting else None,
                opponentGamesEffect=round(opp_games.get(category, 0.0), 1) if counting else None,
                opponentPerformanceEffect=(
                    round(opp_perf.get(category, 0.0), 1) if counting else None
                ),
            )
        )

    notes = _notes(you, opp, rows, complete)
    days = [period_dates[p].isoformat() for p in sorted(period_dates)]
    return MatchupReview(
        matchupPeriod=matchup_period,
        window=[window[0].isoformat(), window[1].isoformat()],
        daysReviewed=days,
        complete=complete,
        basis=basis,
        basisDescription=BASIS_DESCRIPTIONS.get(basis, basis),
        method=(
            "actual = each player's box-score line for every day ESPN has him in a starting "
            "slot, summed. expected = his per-game line on the basis x his NBA team's games on "
            "those same days, so the lineup is the one that really played, not the one "
            "projected beforehand. For counting categories actual - expected = gamesEffect "
            "(per-game line x games he missed) + performanceEffect (what he did in the games "
            "he played vs his line). The per-game lines are TODAY's: season averages already "
            "include the reviewed games, which makes misses look smaller than they were at the "
            "time. unreconciled is ESPN's matchup score minus these box-score sums; anything "
            "there means a stat correction, a day ESPN has not scored yet, or a lineup this "
            "review could not see. Scheduled games come from each player's current NBA team; "
            "one who changed teams carries a scheduleNote, and games he missed for his "
            "earlier team are not counted."
        ),
        yourTeam=you,
        opponentTeam=opp,
        categories=rows,
        actualRecord=_record([r.actualResult for r in rows]),
        expectedRecord=_record([r.expectedResult for r in rows]),
        notes=notes,
    )


def _notes(
    you: ReviewTeam, opp: ReviewTeam, rows: list[ReviewCategory], complete: bool
) -> list[str]:
    notes: list[str] = []
    if not complete:
        notes.append(
            "This matchup period is not finished (or its last day is not final): the review "
            "covers daysReviewed only, and a game in progress may be partial."
        )
    flipped = [r for r in rows if not r.asExpected]
    if flipped:
        notes.append(
            "Categories that did not go as the per-game numbers expected: "
            + "; ".join(
                f"{r.category} (expected {r.expectedResult}, got {r.actualResult})" for r in flipped
            )
        )
    else:
        notes.append("Every category went the way the per-game numbers expected.")
    for label, team in (("Your", you), ("The opponent's", opp)):
        moved = [p.playerName for p in team.players if p.scheduleNote]
        if moved:
            notes.append(
                f"{label} players who changed NBA teams (their scheduled games before the "
                "change are only the ones they played): " + ", ".join(moved)
            )
        missed = [p for p in team.players if p.gamesMissed > 0]
        if missed:
            notes.append(
                f"{label} starters missed {team.gamesMissed} of {team.gamesScheduled} scheduled "
                "games: " + ", ".join(f"{p.playerName} ({p.gamesMissed})" for p in missed)
            )
        swings = sorted(
            (p for p in team.players if p.pointsVsExpected is not None and p.gamesScheduled),
            key=lambda p: abs(p.pointsVsExpected or 0.0),
            reverse=True,
        )[:3]
        if swings:
            notes.append(
                f"{label} biggest scoring gaps vs expected: "
                + "; ".join(
                    f"{p.playerName} {p.pointsVsExpected:+g} points "
                    f"({p.gamesPlayed} of {p.gamesScheduled} games)"
                    for p in swings
                )
            )
        bench = [p for p in team.players if p.benchGamesPlayed]
        if bench:
            notes.append(
                f"{label} bench played games that did not count: "
                + ", ".join(
                    f"{p.playerName} ({p.benchGamesPlayed}, "
                    f"{(p.benchActual or {}).get('points', 0):g} points)"
                    for p in bench
                )
            )
        if team.unreconciled:
            notes.append(
                f"{label} box scores do not add up to ESPN's {team.scoreSource or ''} matchup "
                f"score (score - box scores): {team.unreconciled}. See method."
            )
    return notes


async def review_matchup(
    client: ESPNFantasyBasketballClient,
    team_id: int,
    matchup_period: int | None = None,
    basis: str = DEFAULT_BASIS,
) -> MatchupReview:
    """Fetch a matchup period's lineups, box scores and per-game lines, and review it.

    With no ``matchup_period`` the most recent one with a finished day is reviewed: the
    current one, or the previous one on the first day of a new week.

    Raises:
        ValueError: For an unknown basis, a period with no dates or matchup, or one that has
            not started
    """
    if basis not in BASES:
        raise ValueError(f"Invalid basis: {basis}. Must be one of {list(BASES)}")
    settings = await client.get_league_settings()
    status = settings.status
    anchor = await client._scoring_period_anchor(settings)
    if anchor is None:
        raise ValueError("Could not work out which calendar day ESPN's scoring periods are")
    latest_period, latest_day = anchor

    target = matchup_period
    if target is None:
        target = status.currentMatchupPeriod
        current = await client.get_matchup_period_dates(target, settings)
        if current is not None and current[0] >= latest_day and target > 1:
            target -= 1
    window = await client.get_matchup_period_dates(target, settings)
    if window is None:
        raise ValueError(f"No dates found for matchup period {target}")
    start, end = window
    if start > latest_day:
        raise ValueError(
            f"Matchup period {target} starts {start.isoformat()} and has not been played; "
            "use analyze_matchup for a projection"
        )

    period_dates: dict[int, date] = {}
    day = start
    while day <= min(end, latest_day):
        period_dates[latest_period - (latest_day - day).days] = day
        day += timedelta(days=1)
    period_dates = {p: d for p, d in period_dates.items() if p >= 1}

    matchups = await client.get_matchups(target, team_id)
    matchup: Matchup | None = next(
        (
            m
            for m in matchups
            if team_id in ((m.home and m.home.teamId), (m.away and m.away.teamId))
        ),
        None,
    )
    if matchup is None or matchup.home is None or matchup.away is None:
        raise ValueError(f"No matchup found for team {team_id} in matchup period {target}")
    your_side, their_side = (
        (matchup.home, matchup.away)
        if matchup.home.teamId == team_id
        else (matchup.away, matchup.home)
    )
    opponent_id = their_side.teamId
    if not opponent_id:
        raise ValueError("Opponent team ID not found in matchup")

    async def one_day(period: int) -> tuple[int, list[RosterEntry], list[RosterEntry]]:
        # Sequential on purpose: both teams come from the same ESPN response, so the second
        # call is served from the cache instead of doubling the requests
        mine = await client.get_team_roster(team_id, scoring_period=period)
        other = await client.get_team_roster(opponent_id, scoring_period=period)
        return period, list(mine.entries), list(other.entries)

    days = await asyncio.gather(*(one_day(p) for p in sorted(period_dates)))
    yours = TeamDays(team_id, your_side.teamName, {p: mine for p, mine, _ in days})
    theirs = TeamDays(opponent_id, their_side.teamName, {p: other for p, _, other in days})

    player_ids = sorted({e.playerId for _, mine, other in days for e in (*mine, *other)})
    schedule_through = max(end, latest_day)
    game_dates: dict[int, set[date]] = {pid: set() for pid in player_ids}
    logs: dict[int, dict[int, dict[str, float]]] = {}
    stats: dict[str, dict[int, PlayerStats]] = {}
    if player_ids:
        back = latest_period - min(period_dates) + 3

        async def schedules() -> None:
            # Through the latest scored day, not just the window: a game played later on a
            # day his current team had none shows he had not joined it yet
            for i in range(0, len(player_ids), 50):
                summary = await client.get_players_schedule_summary(
                    player_ids[i : i + 50], start.isoformat(), schedule_through.isoformat()
                )
                for ps in summary.playerSchedules:
                    for game in ps.games:
                        try:
                            played_on = date.fromisoformat(game.date)
                        except ValueError:
                            continue
                        if start <= played_on <= schedule_through:
                            game_dates.setdefault(ps.playerId, set()).add(played_on)

        logs, stats, _ = await asyncio.gather(
            client.get_player_period_logs(player_ids, back),
            fetch_stats(client, player_ids, basis),
            schedules(),
        )

    stat_mapping = client._get_stat_id_mapping()
    lower_wins = {
        name
        for item in settings.scoringSettings.scoringItems or []
        if item.isReverseItem and (name := stat_mapping.get(str(item.statId)))
    } | {"turnovers"}
    categories = list((your_side.categoryScores or their_side.categoryScores or {}).keys())
    if not categories:
        scoring_ids = client._get_scoring_stat_ids(settings)
        categories = [n for i in sorted(scoring_ids) if (n := stat_mapping.get(str(i)))]

    # The last day stays open until ESPN moves on to the next scoring period
    complete = end < latest_day
    return build_review(
        matchup_period=target,
        window=(start, end),
        period_dates=period_dates,
        complete=complete,
        basis=basis,
        yours=yours,
        theirs=theirs,
        logs=logs,
        game_dates=game_dates,
        lines={pid: line_for(stats, basis, pid) for pid in player_ids},
        categories=categories,
        lower_wins=lower_wins,
        your_side=your_side,
        their_side=their_side,
        schedule_through=schedule_through,
    )
