#!/usr/bin/env python3
"""Backtest the matchup projection against weeks that are already played. Read-only.

For every finished matchup period it rebuilds each player's per-game line from games before
that week, projects every team the way analyze_matchup would have, and scores the calls
against the box scores. See espn_fantasy_basketball_mcp/backtest.py for the method.

Usage (from the repository root):

    uv run python scripts/backtest.py                  # your league (real lineups)
    uv run python scripts/backtest.py --public         # no login: hypothetical teams
    uv run python scripts/backtest.py --save data.json # keep what was fetched
    uv run python scripts/backtest.py --load data.json --games-factor 1.0

League mode takes credentials from the environment (ESPN_LEAGUE_ID, ESPN_S2, ESPN_SWID, and
optionally ESPN_YEAR) and falls back to this server's entry in your Claude Desktop config,
like scripts/verify_live.py. Cookie values are never printed or saved.

--public needs none of that. It builds a league that never existed from the most-played NBA
players (ESPN's public data), so it tests the per-game numbers but not your league's lineups.

A file written by --save holds box scores, lineups by team ID and ESPN's matchup scores: no
credentials and no team or manager names, but it is your league's data. Keep it out of git
(*.backtest.json is ignored).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from espn_fantasy_basketball import _default_season  # noqa: E402
from espn_fantasy_basketball_mcp.backtest import (  # noqa: E402
    BASES,
    UNIVERSES,
    BacktestData,
    collect_league_data,
    collect_pool_data,
    run_backtest,
)
from espn_fantasy_basketball_mcp.client import ESPNFantasyBasketballClient  # noqa: E402
from espn_fantasy_basketball_mcp.constants import GAME_PLAYED_RATE  # noqa: E402
from espn_fantasy_basketball_mcp.models import BacktestReport  # noqa: E402


def _pct(value: float | None) -> str:
    return "   n/a" if value is None else f"{value * 100:5.1f}%"


def _range(values: list[float] | None) -> str:
    return "" if not values else f"({values[0] * 100:.0f}-{values[1] * 100:.0f}%)"


def render(report: BacktestReport) -> str:
    """The report as plain text tables."""
    lines = [
        f"Season {report.season}, source: {report.source}, matchup periods "
        f"{report.matchupPeriods}, games factor {report.gamesFactor:g}",
        f"Categories: {', '.join(report.categories)}",
    ]
    if report.reconciliation:
        lines.append(report.reconciliation)
    for universe in report.universes:
        lines += [
            "",
            f"== {universe.name}: {universe.description}",
            f"   {universe.matchups} matchups, {universe.teamWeeks} team-weeks, starters "
            f"played {universe.gamesPlayed} of {universe.gamesScheduled} scheduled games "
            f"({_pct(universe.gamesPlayedRate).strip()})",
            "",
            f"   {'basis':<14}{'calls':>7} {'right':>7} {'90% range':>11} {'vs season':>22}"
            f" {'Brier':>7} {'matchups':>9} {'in 80% range':>13}  fallback/none",
        ]
        for b in universe.bases:
            versus = "" if b.accuracyVsSeason is None else f"{b.accuracyVsSeason * 100:+.1f}"
            if b.accuracyVsSeasonRange:
                low, high = (v * 100 for v in b.accuracyVsSeasonRange)
                versus += f" ({low:+.1f} to {high:+.1f})"
            lines.append(
                f"   {b.basis + ('*' if b.hindsight else ''):<14}{b.categoryCalls:>7} "
                f"{_pct(b.categoryAccuracy):>7} {_range(b.accuracyRange):>11} {versus:>22} "
                f"{b.brierScore if b.brierScore is not None else float('nan'):>7.3f} "
                f"{_pct(b.matchupAccuracy):>9} {_pct(b.intervalCoverage):>13}  "
                f"{b.playerWeeksOnFallback}/{b.playerWeeksWithoutLine} of {b.playerWeeks}"
            )
        reference = universe.bases[0]
        lines += ["", f"   {reference.basis}: by category"]
        lines.append(
            f"   {'category':<22}{'right':>7} {'actual/projected':>17} {'per game':>9} "
            f"{'in 80% range':>13}"
        )
        for c in reference.categories:
            bias = (
                f"{c.meanPercentageError:+.2f} pts"
                if c.meanPercentageError is not None
                else f"{c.actualOverProjected:.3f}"
                if c.actualOverProjected is not None
                else "n/a"
            )
            per_game = "" if c.perGameActualOverLine is None else f"{c.perGameActualOverLine:.3f}"
            lines.append(
                f"   {c.category:<22}{_pct(c.accuracy):>7} {bias:>17} {per_game:>9} "
                f"{_pct(c.intervalCoverage):>13}"
            )
        lines += ["", f"   {reference.basis}: stated win probability against what happened"]
        for row in reference.calibration:
            lines.append(
                f"   {row.probabilityRange:<8} said {_pct(row.meanProbability).strip():>6}, "
                f"won {_pct(row.observed).strip():>6}  ({row.calls} calls)"
            )
    if any(b.hindsight for u in report.universes for b in u.bases):
        lines += ["", "* uses ESPN's projection as it stands today (hindsight)"]
    lines += ["", *[f"Note: {note}" for note in report.notes], "", report.method]
    return "\n".join(lines)


def _league_client(args: argparse.Namespace) -> ESPNFantasyBasketballClient:
    from verify_live import load_claude_desktop_env  # the same credential lookup

    load_claude_desktop_env(args.config, args.server)
    league_id = os.getenv("ESPN_LEAGUE_ID")
    if not league_id:
        sys.exit(
            "ESPN_LEAGUE_ID is not set (and no Claude Desktop config supplied it). "
            "Use --public to run without a league."
        )
    year = args.year or int(os.getenv("ESPN_YEAR") or _default_season())
    return ESPNFantasyBasketballClient(
        int(league_id), year, os.getenv("ESPN_S2"), os.getenv("ESPN_SWID")
    )


async def _collect(args: argparse.Namespace) -> BacktestData:
    if args.load:
        return BacktestData.model_validate_json(Path(args.load).read_text())
    if args.public:
        client = ESPNFantasyBasketballClient(1, args.year or _default_season())
        return await collect_pool_data(
            client,
            pool=args.pool,
            teams=args.teams,
            team_size=args.team_size,
            recent_games=args.recent_games,
            seed=args.seed,
        )
    return await collect_league_data(_league_client(args), args.periods)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--public", action="store_true", help="no league: hypothetical teams")
    parser.add_argument("--load", metavar="FILE", help="use data saved by --save")
    parser.add_argument("--save", metavar="FILE", help="save the fetched data for later runs")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--year", type=int, help="ESPN season ID (default: ESPN_YEAR or current)")
    parser.add_argument("--periods", type=int, nargs="+", help="only these matchup periods")
    parser.add_argument("--bases", nargs="+", choices=BASES, help="bases to test")
    parser.add_argument("--universes", nargs="+", choices=UNIVERSES)
    parser.add_argument(
        "--games-factor",
        type=float,
        default=GAME_PLAYED_RATE,
        help="share of a game each scheduled game counts as (default: the live tool's rate; "
        "1.0 is the tool before that rate existed)",
    )
    parser.add_argument("--reshuffles", type=int, default=10)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--pool", type=int, default=300, help="--public: players to fetch")
    parser.add_argument("--teams", type=int, default=10, help="--public: teams in the league")
    parser.add_argument("--team-size", type=int, default=10, help="--public: starters a team")
    parser.add_argument("--recent-games", type=int, default=3, help="--public: see pool_data")
    parser.add_argument("--config", help="Claude Desktop config (league mode)")
    parser.add_argument("--server", help="server entry in that config (league mode)")
    args = parser.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)

    data = asyncio.run(_collect(args))
    if args.save:
        Path(args.save).write_text(data.model_dump_json())
        print(f"Saved {len(data.games)} players, {len(data.windows)} weeks to {args.save}")
        if not args.save.endswith(".backtest.json"):
            print(
                "Note: only files named *.backtest.json are gitignored; keep this one out of git."
            )
    report = run_backtest(
        data,
        bases=args.bases,
        universes=args.universes,
        matchup_periods=args.periods if args.load else None,
        games_factor=args.games_factor,
        reshuffles=args.reshuffles,
        seed=args.seed,
    )
    print(report.model_dump_json(indent=2) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
