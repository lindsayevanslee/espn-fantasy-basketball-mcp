"""What ESPN's "expected return" date is worth (live feedback, 20 December 2026).

The report: a player out six weeks whose note said he "remains without a timetable" was
projected to play from ESPN's listed date, while a teammate-shaped case two rows down was
correctly called a placeholder. The cause: the long write-up was searched for loose words
("earlier in the week", "his first outing of the season"), and any hit made the date a
reported timeline.

The items below are synthetic but shaped like the entries on ESPN's public injury report of
that day: `details.fantasyStatus` is GTD when the date is only the team's next game the
player has not been ruled out of (also beside status "Out"), OUT when he is ruled out before
it, and OFS for the season. Nothing here touches the network.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from espn_fantasy_basketball_mcp.analysis import expected_games_for
from espn_fantasy_basketball_mcp.client import ESPNFantasyBasketballClient
from tests.test_lineup_feedback import WINDOW, _out
from tests.test_matchup_analysis import TODAY, _day
from tests.test_outcome_range import _analyze, _category
from tests.test_streamers_and_scenarios import PG, _with_opponent

# Hand arithmetic here is in whole games; tests/test_game_played_rate.py covers the real rate
pytestmark = pytest.mark.usefixtures("every_game_played")

classify = ESPNFantasyBasketballClient._return_date_type


def _item(
    short: str,
    long: str = "",
    status: str = "Out",
    flag: str | None = "OUT",
    reported: str = "2026-12-19",
) -> dict:
    """One injury-report item in the live shape."""
    details: dict = {"type": "Knee", "returnDate": "ignored-here"}
    if flag is not None:
        details["fantasyStatus"] = {"description": flag, "abbreviation": flag}
    return {
        "status": status,
        "date": f"{reported}T22:44Z",
        "shortComment": short,
        "longComment": long,
        "details": details,
    }


# (case, item, return date, expected type)
CASES = [
    (
        "the reported bug: out since 10 Dec, 'without a timetable', date = the next game",
        _item(
            "Wing (hamstring) remains without a timetable for a return, a reporter says.",
            "Wing was cleared for individual work earlier in the week, but is not yet close.",
            flag="GTD",
            reported="2026-12-10",
        ),
        "2026-12-21",
        "no_timetable",
    ),
    (
        "no timetable said only in the long write-up, date weeks away",
        _item(
            "Big (hip) has been ruled out for Thursday's game.",
            "Big remains without a clear timetable to return to game action.",
            reported="2026-12-02",
        ),
        "2026-12-26",
        "no_timetable",
    ),
    (
        "out indefinitely, with a date inside the week",
        _item(
            "Star (ankle) is out for Wednesday's game.",
            "The forward can be considered out indefinitely until he is cleared.",
            reported="2026-12-15",
        ),
        "2026-12-23",
        "no_timetable",
    ),
    (
        "the case that was already right: OUT but questionable for the next game",
        _item("Center (ankle) is questionable to face Boston on Sunday.", flag="GTD"),
        "2026-12-20",
        "placeholder",
    ),
    (
        "a stale surgery note does not make a game-time-decision date an estimate",
        _item(
            "Guard underwent a successful arthroscopic procedure Thursday.",
            flag="GTD",
            reported="2026-10-29",
        ),
        "2026-12-21",
        "placeholder",
    ),
    (
        "a re-evaluation that has come due is still only the next game",
        _item(
            "Big (foot) will be re-evaluated in approximately two weeks.",
            flag="GTD",
            reported="2026-12-07",
        ),
        "2026-12-22",
        "placeholder",
    ),
    (
        "day-to-day, and the long note says 'season' in passing",
        _item(
            "Wing (knee) is listed as doubtful for Sunday's game.",
            "If he misses his first outing of the season, others see more minutes.",
            status="Day-To-Day",
        ),
        "2026-12-21",
        "placeholder",
    ),
    (
        "ruled out today: the date is the game after, four days from the report",
        _item("Center (back) won't play Sunday in Toronto."),
        "2026-12-23",
        "placeholder",
    ),
    (
        "ruled out today, and the long note says 'weeks' in passing",
        _item(
            "Guard (hamstring) has been ruled out for Sunday's game.",
            "He has now missed two weeks of action.",
        ),
        "2026-12-21",
        "placeholder",
    ),
    (
        "a stated duration",
        _item("Guard (knee) will miss at least two more weeks.", reported="2026-12-10"),
        "2026-12-27",
        "reported",
    ),
    (
        "a re-evaluation date ESPN has not turned into a game-time decision",
        _item("Wing (ankle) will be re-evaluated in seven to 10 days.", reported="2026-12-13"),
        "2026-12-23",
        "reported",
    ),
    (
        "a range of weeks",
        _item("Big (foot) is expected to miss 10-to-12 weeks.", reported="2026-12-04"),
        "2027-03-02",
        "reported",
    ),
    (
        "until a named point in the season",
        _item("Star (knee) will be sidelined until at least the All-Star break."),
        "2027-02-26",
        "reported",
    ),
    (
        "out for the season",
        _item("Guard will miss the remainder of the season.", flag="OFS"),
        "2027-10-01",
        "reported",
    ),
    (
        "no timeline in the note, but ESPN lists a date well past the report",
        _item("Wing (ankle) has been ruled out for Monday's game.", reported="2026-11-23"),
        "2027-03-02",
        "reported",
    ),
    (
        "'at least' counted in games is not a timeline",
        _item("Wing (calf) will miss at least the next two games."),
        "2026-12-22",
        "placeholder",
    ),
]


@pytest.mark.parametrize("case, item, return_date, expected", CASES, ids=[c[0] for c in CASES])
def test_return_date_types(case, item, return_date, expected):
    kind, note = classify(item, return_date)
    assert kind == expected, note
    assert note


def test_no_return_date_has_no_type():
    assert classify(_item("Guard (knee) is out."), None) == (None, None)
    assert classify(None, None) == (None, None)


def test_the_long_write_up_is_not_searched_for_a_timeline():
    """Only the headline counts; the long note is read when there is no headline at all."""
    long = "He will be re-evaluated in three weeks."
    far = "2027-01-15"
    with_headline = _item("Guard (knee) is out for Friday's game.", long, reported="2026-12-19")
    assert classify(with_headline, "2026-12-21")[0] == "placeholder"
    only_long = _item("", long, reported="2026-12-19")
    assert classify(only_long, far) == (
        "reported",
        "ESPN's note gives a timeline; the return date reflects it",
    )


def test_items_without_the_flag_still_classify():
    """Older or partial payloads carry no details.fantasyStatus."""
    assert (
        classify(_item("questionable Monday", status="Day-To-Day", flag=None), "2026-12-21")[0]
        == "placeholder"
    )
    assert classify(_item("out at least two weeks", flag=None), "2027-01-05")[0] == "reported"
    assert classify({"status": "Out", "shortComment": "out"}, "2027-01-05")[0] == "reported"
    assert classify({"status": "Out", "details": "not a dict"}, "2027-01-05")[0] == "reported"


# ------------------------------------------------------------------ what the projection does
def _dates(*offsets: int) -> list[date]:
    return [TODAY + timedelta(days=o) for o in offsets]


def test_a_date_with_no_timetable_counts_no_games():
    entry = _out(1, PG, _day(1), "no_timetable")
    games = expected_games_for(entry, _dates(1, 2, 3), WINDOW[1], TODAY, weekly_lock=False)
    assert games.playable == 0 and games.counted == 0 and games.scheduled == 3
    assert "its note says there is no timetable for a return; no games counted" in games.note
    reported = expected_games_for(
        _out(1, PG, _day(1), "reported"), _dates(1, 2, 3), WINDOW[1], TODAY, weekly_lock=False
    )
    assert reported.playable == 3, "the same date as a reported timeline keeps its games"


@pytest.mark.asyncio
async def test_a_no_timetable_player_gets_a_what_if_instead_of_games(monkeypatch):
    """The projection leaves him out; returnScenarios says what changes if he does play."""
    star = _out(201, PG, _day(1), "no_timetable")
    analysis = await _analyze(monkeypatch, **_with_opponent(star, [_day(1), _day(2)]))
    assert _category(analysis, "points").opponentProjected == pytest.approx(300.0), (
        "none of his games count"
    )
    [scenario] = analysis.outcomeRange.returnScenarios
    assert scenario.playerId == 201 and scenario.returnDateType == "no_timetable"
    assert scenario.gamesAssumed == 2.0
    note = next(n for n in analysis.strategyNotes if n.startswith("What if the opponent's"))
    assert "no_timetable" in note
