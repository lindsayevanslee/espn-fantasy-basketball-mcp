# Changelog

## [Unreleased]

### Added
- `scripts/backtest.py` (with `espn_fantasy_basketball_mcp/backtest.py`): a research harness
  that measures how accurate the matchup projection has been, on every finished week for
  every team in the league. It is not exposed as a tool; it exists so changes to
  `analyze_matchup` can be tested against what happened. Each player's per-game line is
  rebuilt from his game log up to the day before the week, so nothing from the week itself
  is used; teams are projected from the lineups they really started and scored against the
  box scores. The league's real matchups are joined by every pairing of its teams each week
  and by hypothetical teams dealt at random from the started players. It reports, per
  basis, the share of category calls that were right (with a range from resampling whole
  weeks and the difference from the season basis), whether the win probabilities came true,
  how often totals landed in the 80% range, and how many scheduled games starters played.
  `--public` runs it with no league and no login on a hypothetical league built from ESPN's
  public player data, and `--save` / `--load` keep a run's data for repeating offline.
- `get_season_games` (client): a player's whole season by day, including the games his NBA
  team played without him and the team he was on for each. Checked against team schedules
  on 2026-12-20: the entries are exactly his team's games, and season averages rebuilt from
  them matched ESPN's for 60 of 60 players.

- `review_matchup`: a matchup week after the fact. It rebuilds the week from the lineup ESPN
  has on record for each day and every player's box-score line for that day, and sets it
  beside what the per-game numbers expected for the same lineup: per category (actual and
  expected result, and for counting categories the miss split into games missed and output
  in the games played), per team (games scheduled / played / missed, and ESPN's own score
  with any difference from the box-score sums listed as `unreconciled`) and per player
  (slots by day, actual and expected totals, games played on the bench that did not count).
  Answers "why was the projection off" with data instead of estimates.

- `optimize_lineup(exclude_ids=[...])`: the best lineup without a player. An excluded player
  is never given a starting slot, not even to fill an empty one, so every option is a full
  projection without him. `currentIsBest` is false when the current lineup starts him, the
  notes compare the current lineup with the best one without him, and `excludedPlayers`
  echoes the names. A player whose starting slot ESPN has already locked cannot be benched;
  the notes say so. (Reported live 2026-12-20: there was no tool-verified lineup without a
  player the user did not expect back.)
- `rank_streamers` options say where the player is in the pool: `availabilityStatus`
  (`FREEAGENT`, `WAIVERS` or `ONTEAM`), `waiverProcessDateISO` and `availabilityNote`. The
  notes name the options that are waiver claims, and say so when ESPN gave no status.

### Changed
- A scheduled game of a player who is not ruled out now counts as 0.92 of a game
  (`GAME_PLAYED_RATE`) in `analyze_matchup`, `simulate_roster_move`, `optimize_lineup` and
  `rank_streamers`, instead of a whole one. Players miss games nobody announced in advance
  (rest, late scratches, new injuries): replayed over seven finished weeks of real box
  scores (`scripts/backtest.py --public`), the per-game numbers were right but started
  players played 89 to 91% of their teams' games, so projected totals ran about 10% high.
  `expectedGames` is therefore 3.68 for four scheduled games, reported to two decimals, and
  `expectedGamesBreakdown` gains a line for that discount so its lines still add up.
- Ranges and win probabilities are wider: whether each game is played is now part of the
  spread, and missed games are treated as coming in runs (`MISSED_GAMES_TOGETHER`, measured
  at 0.28 to 0.35 from 700 player-weeks). On the same replay the old arithmetic's 80% ranges
  held 69% of results and a stated 85% chance came true 78% of the time; the new one gives
  81% and 82%, on early and late weeks alike. Which side is ahead before a week starts does
  not change (every team is discounted alike), so the share of categories called right is
  the same 71.7%. The measurement is from NBA-wide public data, not from any one league;
  `scripts/backtest.py` against your own league will say whether 0.92 fits it.
- A streamer on waivers is no longer credited with games before his claim processes: those
  games are left out of his projection, and `availabilityNote` says how many.
- The default `basis` of `analyze_matchup`, `simulate_roster_move`, `optimize_lineup` and
  `rank_streamers` is now `blend` instead of `projections`. ESPN's rest-of-season projections
  alone ran 10-13% above what the same players had actually averaged (the starters on both
  sides of a 2026-11 matchup). Pass `basis="projections"` for the old behaviour.
- `blend` weights season actuals by sample size: half the line once a player has 10 games,
  `games / 20` before that. It used to be a plain mean, which let one short game drag a
  returning player's line halfway to nothing. Players with 10+ games are unchanged.

### Fixed
- A player out for weeks with "no timetable" could be projected to play from ESPN's listed
  return date. The date was called a reported timeline whenever the long write-up contained
  a word like "week" or "season" ("cleared for individual work earlier in the week"), which
  nearly every write-up does; on 2026-12-20 that made the optimizer start a player whose
  note read "remains without a timetable for a return", while a similar player was correctly
  called a placeholder. `injuryReturnDateType` is now decided from ESPN's structured fields
  first: a note saying there is no timetable (or "out indefinitely") gives the new type
  `no_timetable`; ESPN's game-time-decision flag (`details.fantasyStatus` GTD, which on that
  day's report marked exactly the 39 entries dated the team's next game) or a day-to-day
  status gives `placeholder`; only a timeline in the headline, or a date well past the
  report, gives `reported`. Checked against all 114 entries of that day's report: 29 dates
  that had been called reported are now `placeholder` or `no_timetable`, none moved the
  other way. Neither type counts games; `returnScenarios` still shows what changes if the
  player does play.
- `review_matchup` overcounted the scheduled games of a player who changed NBA teams. It
  counted his current team's games in the week and, on top, every game he played, so a
  player traded after the reviewed week showed 7 scheduled games in 7 days (his new team's 4
  plus the 3 he played for his old one) and 4 "missed" (seen live 2026-12-20, twice on one
  roster). That inflated the team's games missed, its expected totals and the games effect
  of every category. A game played on a day the current team had none now marks him as
  having been elsewhere: up to his last such game only the games he played count as
  scheduled. The schedule is read through the latest scored day so a trade after the week
  is seen too, and the player carries a `scheduleNote`.
- `get_transactions` only returned the current day's moves: ESPN's `mTransactions2` answers
  for one scoring period per request (seen live 2026-11-29: an opponent's drop made the day
  before was missing until that day was asked for). Without `scoring_period` it now requests
  each of the last `days` days (default 14, up to 60) through the day moves made now take
  effect, merges them, and reports the range in `periodsSearched`. One failed day no longer
  loses the rest.
- The matchup tools read ESPN's end-of-day score (`cumulativeScore`), which takes a day's games
  only once that scoring period is final, while counting a game as "played" from tip-off. From
  the first tip of the day until ESPN closed it, that day's games were in neither the current
  score nor the remaining games: on 2026-11-29 at 21:40 CT `get_my_current_matchup` showed a
  1-7 score with every game of the day missing (8 player-games on one side, 5 on the other)
  and `analyze_matchup` projected from it with 0 games remaining. `get_matchups`,
  `get_my_current_matchup` and `analyze_matchup` (and the tools built on it) now request
  `mMatchupScore` and use ESPN's live totals (`cumulativeScoreLive`) when present. Each side
  carries `scoreSource` ("live" / "final") and the matchup a `scoreNote`. When only the
  end-of-day score is available, every game on ESPN's current scoring day is projected,
  started or not, and the note says how many games that is per side.
- Under a weekly lineup lock, a player dropped mid-week who is still locked into a starting
  slot keeps scoring for that team until the matchup period ends, but he was removed from the
  roster as a stale entry, so that team was projected a starter short. He is now kept, flagged
  `droppedStillInLineup` on the entry, the roster and `opponentPlayers`, and named in
  `strategyNotes`. Dropped bench/IR players, daily-lock leagues and next week's rosters are
  unchanged (still removed, still listed in `staleEntriesRemoved`).
- Turnovers were projected, and counted in the current and projected records, as won by the
  team with MORE turnovers. `analyze_matchup`, `simulate_roster_move` and `optimize_lineup`
  now treat turnovers (and any category the league marks `isReverseItem`) as lower-wins:
  `currentLead` / `projectedLead` are flipped for such a category so positive is always good,
  and `lowerIsBetter` says so. Raw totals are unchanged. Projected records that included
  turnovers can change by one category, and the optimizer no longer rewards turnovers.
- `optimize_lineup` options reshuffled starters between slots even when the ten starters were
  unchanged (live report: option 1 had Black at SG and Holiday at G while the lineup as set
  had the reverse). Every starter who stays a starter now keeps his current slot and only
  newcomers are placed; a full reshuffle happens only when a newcomer has no eligible slot
  left. An option with `isCurrent` true now echoes `currentLineup` exactly.
- The alternate-basis strategy note said the bases "disagree on 3 categories" while showing
  the same record on both, because the only difference was closeness (live report). The note
  now separates a different result ("gives a different result in N categories: ...") from a
  different closeness ("agrees with every result but differs on how close ... are").
- A player in both `absent_ids` and `missed_games` had the latter silently overridden; the
  `absences` list now says absent_ids won and asks for one or the other.
- Unknown-argument suggestions put spelling before meaning, so `bench_ids` suggested
  `absent_ids` first; a synonym table (bench -> sit_ids, out -> absent_ids, miss ->
  missed_games, week -> matchup_period, ...) is consulted first, camelCase names are split,
  and at most two suggestions are given.
- Percentage projections' made/attempted are reported to two decimals so the ratio reproduces
  `yourProjected` instead of being out by rounding.
- `analyze_matchup` docstring says that IR players are not start/sit candidates (they appear
  in `expectedGamesBreakdown` only) and that `availabilityNote` is present only when a
  player's games are discounted.

### Added
- `rank_streamers` tool: ranks free agents by what each does to the matchup when swapped in
  for the player you would drop, in one call (live feedback: comparing four free agents took
  one `simulate_roster_move` call each, and the free-agent list does not show games in the
  period). Candidates are the most-owned free agents (`pool_size`, default 25, max 50) or
  `candidate_ids`. Each is tried in the dropped player's starting slot and, in a weekly-lock
  league, in every starting slot he is eligible for, and shown at his best; slots ESPN has
  locked for a week in progress are left alone. Ranked by the change in expected category
  wins when the league's standings count every category, otherwise by the change in matchup
  win probability. Each option has games left in the period, placement, categories that flip,
  per-category win-probability changes, the same swap on the alternate basis, a note when
  ESPN's projection is 25% or more away from his season points (five or more games), and
  roster legality. Schedules, stats and game logs are fetched once for the whole pool; only
  the legality check is per option returned.
- `analyze_matchup` adds `outcomeRange.returnScenarios`: for each player on either team
  listed OUT with a return date inside the window whose games are not counted (ESPN's
  next-game placeholder, or a date that has passed), the matchup re-run with him playing
  from that date, with a strategy note (live feedback: an opponent's star was OUT on a
  placeholder date and the tool could not say what his return would cost).
- `outcomeRange.standingsUnit` / `standingsNote` say whether the league's standings count
  every category (H2H Each Category: expected category wins is the figure that matters) or
  one result per matchup, and the odds note leads with that figure (live feedback: the
  matchup win probability was quoted in a league that counts categories).
- `simulate_roster_move` reports the same move on the alternate basis
  (`alternateProjectedRecordBefore/After`, `alternateExpectedCategoryWinsBefore/After`) and
  its summary gives the change in expected category wins and warns when an added player's
  ESPN projection is far from his season actuals.
- Range of outcomes on the matchup projection. Each `categoryProjection` carries `yourRange`
  / `opponentRange` (central 80% intervals), `leadStdDev` and `winProbability` /
  `tieProbability` / `lossProbability`; `analyze_matchup` adds `outcomeRange` (matchup win /
  tie / loss probability, expected category record, the five most likely records, toss-up
  categories, how many players' spreads came from their own game logs, and the method) and a
  strategy note. `simulate_roster_move` reports the matchup win probability and expected
  category wins before and after (and per-category win probability on each delta);
  `optimize_lineup` options carry both, without changing the ranking. The spread is a normal
  approximation (`espn_fantasy_basketball_mcp/outcomes.py`): one game's variance is the
  player's dispersion x his per-game average, a DOUBTFUL game is a coin flip, the error in
  the average is carried through, and FG% / FT% makes are binomial. Categories are combined
  as if independent, so the matchup probability is somewhat overconfident; the method text
  says so.
- `get_player_game_logs` on the client: each player's most recent games (30 by default) as
  box-score lines, from ESPN's per-game stat sets. One extra ESPN request per analysis. A
  player's own game-to-game spread is used once he has 5 logged games, shrunk toward
  league-typical values measured from live game logs on 2026-11-22; if the request fails the
  league values are used and the analysis still returns.
- The test suite now blocks the client's real HTTP GET for every test (`conftest.py`), so a
  code path that slips past the mocks fails instead of reaching ESPN.
- `scripts/verify_live.py` checks that every category has a consistent range and win
  probability, that the matchup probabilities sum to 1, and that game logs reached the range.
- `optimize_lineup` tool: for a weekly-lock league, evaluates every valid assignment of your
  players to the starting slots with the matchup projection and ranks the lineups by projected
  category wins, then ties, then margins clipped to three close-thresholds per category. Locked
  slots stay put mid-week; players with no playable games are never started unless a slot
  would be empty; the search is capped at 5000 lineups with a note when trimmed. Each option
  lists the lineup, bench, record, categories won and lost, and the changes from the current
  lineup. A daily-lock league gets the current lineup back with an explanation.
- `analyze_matchup` re-runs the projection on the alternate basis (season actuals against
  ESPN projections, or the reverse) and flags categories where the two give a different result
  or one calls close and the other clear: `basisDisagreements`, `alternateProjectedRecord`,
  and per-category `alternateResult` / `alternateCloseness` / `basesAgree`, plus a strategy
  note. Live feedback: projections called four categories coin flips, season actuals none.
- `simulate_roster_move` takes `absent_ids` (misses every remaining game) and `missed_games`
  (misses the next N) for "what if he does not play"; slots are unchanged so an absent starter
  is a dead slot, and `absences` says what was simulated.
- Unknown tool arguments are rejected. The SDK's argument model ignored unknown fields, so a
  misspelt parameter (`bench_ids` for `sit_ids`) ran as if omitted and returned a normal-looking
  answer. The error now names the accepted arguments and the closest matches.

### Fixed
- A lineup-only or absence-only simulation ran the add/drop legality check and so carried an
  "if ESPN rejects this add" warning with nothing added; legality is now checked only when
  there are adds or drops.
- `can_add_player` raised the centre-eligibility warning even when its own evidence line said
  ESPN was not counting eligibility; where the current roster already exceeds a limit by
  eligibility, the evidence line now covers the after-move count and the warning is dropped.
  The warning's "if ESPN rejects this add" reads "a move this tool allowed" when nothing is
  being added.

### Fixed
- Pending adds were missing from next week's projection and the legality check. An add made
  after today's games started is applied by ESPN from `status.transactionScoringPeriod` (live,
  2026-11-14: Queta appeared on the scoring-period-28 roster, not today's), while both tools
  read today's roster, so `analyze_matchup` projected without him and `can_add_player` said
  "already on your roster" while counting 12 players and 3 centres. Both now use the
  effective roster: today's players plus those ESPN lists for the transaction period (and,
  for a future week, the week's first day), with `Roster.pendingAdds` naming them and the day
  they take effect. Their games are counted only from that day. `can_add_player` reports
  `rosterScoringPeriod` / `rosterNote` and says when an "already on your roster" player is a
  pending add. Pending adds whose effective day falls after the current week are left out of
  this week's projection, and the roster note says so.

### Added
- Lineup-swap simulation: `simulate_roster_move` takes `start_ids` and `sit_ids` ("start
  Sheppard, sit Dunn"). A started player takes the sat player's slot when eligible, or an open
  starting slot; a sat player goes to the bench. Ineligible slots, players not on the roster,
  no open slot and slots ESPN has locked are reported in `lineupWarnings`; `started`,
  `benched` and `lineupChanges` say what was simulated. Adds may be started in the same call.
- Attempt counts behind FG% and FT%: per-game lines (`basisPerGame`, `seasonPerGame`,
  `projectedPerGame`) carry made/attempted shots, every player has `projectedTotals` (per-game
  times games counted), percentage `categoryProjections` carry current and projected
  made/attempted for both teams, and `categoryDeltas` carry your made/attempted before and
  after, so a percentage effect can be checked to the shot.

### Fixed
- Projections counted every non-IR player, bench included, in weekly-lock leagues, where a
  bench player's games never reach the score (live feedback, 2026-11-15). Under
  `FIRSTGAME_WEEKLY` / `INDIVIDUAL_FIRSTGAME_WEEKLY` only starting slots count now, for both
  teams. Bench players are still ranked for start/sit on what they would play; each player
  carries `gamesInProjection` and `countsInProjection` beside `expectedGames`,
  `benchPlayersNotCounted` lists yours, the breakdown shows the discount, and the reasoning
  says whether the slot can still be changed (next week, not yet locked, locked for the week).
  Daily-lock leagues are unchanged and `projectionMethod` states the assumption either way.
- A player listed OUT contributed nothing even when ESPN's return date fell inside the week.
  A reported return date now keeps the games on and after it (a stale date, a date after the
  window, or ESPN's next-game placeholder for day-to-day players still give zero), and the
  breakdown, warning and `availabilityNote` show the arithmetic ("2 of 3 game(s) on or after
  it count").
- `simulate_roster_move` put every added player on the bench and then claimed the deltas
  assumed he played. An added player now takes a dropped starter's slot when it can still be
  filled (the week has not started, or ESPN says the slot is unlocked), `placements` says
  where each went, and under a weekly lock a benched add is reported as contributing nothing
  with advice to drop a starter instead. Legality warnings are repeated in the summary.

### Added
- `ESPN_POSITION_LIMIT_BASIS` (`primary`, the default, or `eligibility`) chooses which count
  the position-limit verdict uses, since ESPN does not document which it enforces for
  basketball; the eligibility warning now says to set it if ESPN rejects an add. `can_add_player`
  reports `positionCountsNow*` beside the after-move counts, `positionLimitBasisSetting`, and
  `positionLimitEvidence`: a roster ESPN already accepted that exceeds a limit by eligibility
  shows eligibility is not the rule.

### Fixed
- A roster requested for another scoring period still carried today's games in each entry's
  `todaysGame`, which made a Wednesday roster look like a frozen Monday payload (live report).
  The scoreboard is now fetched for the roster's own date; `Roster.gamesDate` and
  `todaysGame.date` say which day the games are for.
- ESPN also uses `INDIVIDUAL_FIRSTGAME_WEEKLY` for lineup locks (each player's slot locks at
  his first game of the week), seen live; it is now described and treated as a weekly lock in
  every roster note, lineup warning and simulation caveat. An unknown rule gets an explicit
  "not recognised, trust the per-slot flags" note instead of daily-lock advice.

### Added
- The server can now be used from the Claude mobile app and claude.ai as a remote MCP server.
  `MCP_TRANSPORT=streamable-http` serves the tools over Streamable HTTP at `/mcp`, gated by a
  bearer token (`MCP_AUTH_TOKEN`, required; constant-time comparison; never accepted in the
  URL) with an open `/health` (not `/healthz`, which Cloud Run reserves). A `Dockerfile` packages it for Cloud Run, Fly.io, Railway, or
  Render. Claude Desktop is unaffected: stdio remains the default.
  (`espn_fantasy_basketball_mcp/http_transport.py`, `tests/test_http_transport.py`.)
- `MCP_AUTH_MODE=oauth` adds a single-user OAuth 2.1 sign-in (`espn_fantasy_basketball_mcp/oauth.py`)
  so the hosted server can be added to claude.ai as a custom connector on any account: Claude
  registers itself (DCR), the owner pastes `MCP_AUTH_TOKEN` on a login page once, and PKCE-bound
  codes are exchanged for 1-hour access tokens and 30-day refresh tokens. Clients, codes and
  tokens are HMAC-signed rather than stored, so it needs no database and survives scale-to-zero.
  Client registration only accepts Claude's callback URL and loopback callbacks. Requires
  `MCP_PUBLIC_URL`. Also serves the RFC 9728 metadata at the path the SDK's own 401 points to,
  which the SDK does not. (`tests/test_oauth.py` drives the full flow in-process.)
- The hosted server answers an authenticated `GET /mcp` with `405` instead of opening the
  optional long-lived event stream, which the MCP spec permits. The server never pushes
  messages, and on hosts that bill by open-request time (Cloud Run) a held stream would keep an
  instance billable. Unauthenticated `GET` still gets the `401` discovery challenge.
- The README has a verified Cloud Run walkthrough: one-step deploy using the service's
  predictable URL, secrets entered without touching shell history, a dedicated least-privilege
  service account, an instance cap and request timeout, and a cost table. The image is now a
  two-stage build (225 MB, was 409 MB) whose runtime user cannot modify the code.
- Cloud Run guide: league ID and team ID are stored in Secret Manager with the cookies, so no
  later command needs them typed. Updating the deployed server is one self-contained,
  re-runnable block (pull, build, redeploy, verify) that leaves the service's settings alone
  and stops before deploying if the code is not ready. Added a no-terminal route through the
  Cloud console (connect the service to the repository; deploy on merge or on demand), a
  self-contained block for refreshing an expired cookie, and a one-time block for moving the
  IDs to secrets on an existing service. `tests/test_readme_deploy.py` runs each block against
  stand-in `gcloud`, `git` and `curl` commands.
- Cloud console update route rewritten from a real setup: start from the existing service's
  own page (the list page's **Connect repo** builds a separate service), the exact fields to
  set, a step that confirms the trigger's `_SERVICE_NAME` and `_DEPLOY_REGION` before the
  first merge (with a read-only Cloud Shell equivalent), and a one-off test run. States what a
  triggered build does: it swaps the image with `gcloud run services update` and leaves every
  setting in place.
- The console route now covers creating the service from the console as well as connecting an
  existing one, with a field-by-field table of the service form (name, region, authentication,
  billing, scaling, port, memory, timeout, instance limit, variables, secrets, service
  account) mapped to the flags the Cloud Shell deploy uses. A test keeps the table and the
  command in step.
- The cost section recommends a Cloud Run spend cap ($5 a month) as a hard stop, alongside
  the project-wide budget alert, and says what a capped service does and when it resumes.
- Claude Code cloud sessions (claude.ai/code and the Claude mobile app's Code tab) now install
  the locked dependencies at startup via `.claude/hooks/session-start.sh`, so tests and linters
  work from the first message. `CLAUDE.md` records the project conventions for those sessions.
- Rosters carry `requestedScoringPeriod` and `espnScoringPeriodId` (what ESPN echoed), and the
  note flags a mismatch, so "did I get the day I asked for" is answerable from the response.
  Each scoring period is its own ESPN request and cache entry (the cache key includes the
  query parameters); a test pins that.
- Lineup-lock awareness. Rosters and `analyze_matchup` report the league's `lineupLockRule`
  and description, and every lineup message is written for the rule in force: with daily
  locks (INDIVIDUAL_GAME) the roster note points at tomorrow's scoring period and warnings say
  "move to bench"; with weekly locks (FIRSTGAME_WEEKLY) the note says the lineup is locked
  until the next matchup period and when that starts, warnings for the week in progress say
  nothing can change, warnings for next week say to act before the first game, and
  `simulate_roster_move` notes that an added player cannot start until next period.

### Added
- `simulate_roster_move` tool: re-runs the matchup projection before and after hypothetical
  drops and adds, on one basis for both teams, and returns per-category deltas, which
  categories flip, the change in expected games, how the added players project, and a
  roster-legality check. No more mixing bases by hand.
- `can_add_player` tool and `check_roster_move`: roster size against the league limit,
  position counts against the position limits (by primary position for the verdict, by slot
  eligibility as a warning, since ESPN does not document which it enforces), acquisitions
  left this matchup, and each player's availability (free agent, on waivers, owned).
- `analyze_matchup` takes `basis` (projections, season, last_7, last_15, last_30, blend) and
  applies it to both teams; the response states the basis, lists players who fell back to
  projections, and gives every player's basis, season and projected per-game lines side by
  side. Every non-IR rostered player is listed in `playerRecommendations` (those who cannot
  play at priority 1), so the list matches `get_team_roster`.
- Closeness has a "near" band: `closeness` is close, near (within 1.5x the close threshold)
  or clear, with `nearThreshold`; `nearCategories` is returned and the strategy notes name the
  close and near categories to prioritise and the far-behind ones not worth chasing.
- `get_free_agents(verbose=true)` returns `projections` beside `stats`; `compare_players`
  takes `timeframe` and returns `bases` with the same players on season, projections and the
  requested timeframe, plus `winners_by_basis`.
- Injury context: `injuryReturnDateType` says whether ESPN's return date is a reported timeline
  or its next-game placeholder for day-to-day players; roster and free-agent stats carry
  `teamGamesPlayed` and `gamesMissed` so "2 of 10" is visible.
- `status.transactionMatchupPeriod`, `transactionScoringPeriodDate` and `transactionNote`
  say which matchup period an add made now counts against.

### Fixed
- `analyze_matchup` for a future week read the roster ESPN stores for that week's first day,
  which can lag an add made today. Players now come from today's roster (the same source as
  `get_team_roster`); only lineup slots come from the planned lineup. `rosterSource` says so.
- `strategyNotes` told you to prioritise the categories you were losing by most; they now
  follow the closeness classification.

### Changed
- Tools that return several items (`get_league_teams`, `get_free_agents`, `get_matchups`,
  `get_nba_schedule`, `get_transactions`, `get_available_players`, `get_trending_players`,
  `search_players`, and `get_player_stats` with a list of IDs) now return one object,
  `{"count": N, "<items>": [...]}`, instead of a bare list. FastMCP turns a returned list into
  one content block per element, so Claude was receiving each free agent as a separate
  top-level object. A test asserts no tool is annotated to return a list.

### Security
- The ESPN cookies (`espn_s2`, `swid`) are no longer tool parameters on any of the 22 tools.
  They are read from `ESPN_S2` / `ESPN_SWID` only. A cookie passed as a tool argument would have
  been written into the conversation transcript; a test now fails if any tool schema exposes
  them.

### Fixed
- `get_team_season_stats` reported ESPN's record as `matchupWins` / `matchupLosses`. In an H2H
  Each Category league that record counts categories (4-12 after two weeks of eight categories),
  so it was a category record relabelled. The matchup W-L-T is now derived from the schedule's
  decided results (`completedMatchupPeriods` says how many it covers, ties are a count, not
  null), ESPN's record is alongside as `espnRecord` with `espnRecordType` /
  `espnRecordDescription`, and `gamesBack` is on the matchup record with a description.
  `totalGamesPlayed`, which ESPN always sends as 0, is gone.
- Roster lock notes said "pass scoring_period=N", a parameter `get_my_current_matchup` does not
  have. The note now names the tool that has it (`get_team_roster`), and a test checks that
  every parameter named in a response note exists on the tool it names.
- A player ESPN sends no stat line for had `stats: null`; it now has `gamesPlayed: 0` with a
  note.
- `get_player_stats(timeframe="projections")` could pick a previous season's projection set
  when ESPN sent both; the requested season's set is preferred.

### Added
- `get_league_teams`: `isMyTeam`, `standingsRank` (teams are returned in standings order),
  ESPN's `playoffSeed`, and `matchupRecord` (matchup-level W-L-T from completed periods). A
  `matchupAcquisitionTotalsNote` explains an acquisition entry for a period that has not
  started.
- `injuryStatusNote` on roster and free-agent players when ESPN fantasy's status and ESPN's
  NBA injury report disagree by two steps or more (OUT vs. "probable"), saying which is which.
- `get_league_settings`: `lineupLocktimeDescription` explains `INDIVIDUAL_GAME` and
  `FIRSTGAME_WEEKLY`, and says plainly when a code (such as `INDIVIDUAL_FIRSTGAME_WEEKLY`) is
  not recognised, pointing at the per-slot `lineupLocked` flags.
- Matchup sides carry `categoryWins` / `categoryLosses` / `categoryTies` for the week so far.
- `analyze_matchup`: `projectionMethod` states how projections are built; `expectedGamesBreakdown`
  itemises why expected games are below games remaining (one line per discounted player, with
  the arithmetic); `opponentPlayers` shows the opponent's roster as the projection sees it;
  each category projection carries `closeThreshold` and a `closenessRule`; each recommendation
  carries `closeCategoriesHelped` / `closeCategoriesHurt` and `injuryDetails`.

### Changed
- `analyze_matchup` closeness is per category: counting stats use a per-category margin
  (`CLOSE_MARGINS`, roughly two strong player-games, so blocks at 0.4 and points at 0.4 are not
  judged on one scale) and percentages are judged in made shots over the projected attempts
  (`CLOSE_PERCENTAGE_MAKES`), so an FG% lead worth one basket is close; the flat 0.002 was not.
- `analyze_matchup` start/sit priority is driven by close categories. Helping a close category
  is worth most, hurting one costs, helping a category you trail by a wide margin earns a little,
  and hurting a category already projected lost by a mile costs nothing (a shot-blocker is no
  longer ranked last for hurting points, assists and threes you were losing anyway). The
  "helps" thresholds were tightened (blocks 1.0, threes 2.0, steals 1.2, points 18, rebounds 7,
  assists 5) and every claim in `reasoning` shows the per-game number behind it.
- Tool output leaves out null fields and the raw `cumulativeScore` stat-ID block (category
  scores, component stats and category W/L/T carry the same data by name). Slim rosters
  (`get_my_current_matchup` without `verbose`) also drop numeric `eligibleSlots` (names are
  kept), `jersey`, keeper values and the millisecond acquisition date. A current-matchup
  response is roughly half the size it was.
- Synthetic fixtures: team records now sum to one completed period of nine categories and match
  the period-1 cumulative scores, so the category-record invariant holds on the fixture league.

### Fixed (earlier in this release)
- `get_nba_schedule(date=...)` always returned today's games: ESPN's scoreboard reads the
  `dates` query parameter and silently ignores `date`. (Ported from the unmerged PR #14.)
- Per-game stats were read from a key ESPN does not send (`averages`); the real key is
  `averageStats`, confirmed in recorded payloads. The code had been recomputing per-game numbers
  from season totals and games played, which failed whenever ESPN omitted stat 42 and was the
  root cause of the "gamesPlayed 0 with 76 FTA" report. Both keys are now read, ESPN's first.
  (Ported from PR #14.)

### Added
- `get_transactions` tool (ESPN `mTransactions2` view): recent adds, drops, waiver claims and
  trades, newest first, with player and team names and a one-line summary, filterable by team
  or scoring period. Answers "who dropped this player and when". ESPN logs every lineup save
  as a `ROSTER` / `FUTURE_ROSTER` transaction; those are hidden unless
  `include_lineup_changes=true`, while a drop made from the roster page (a `ROSTER`
  transaction with a `DROP` item) is always shown as a "roster move".
- Waiver state on free agents and search results: `availabilityStatus` (FREEAGENT = addable
  now, WAIVERS = ESPN's "WA" flag), `waiverProcessDateISO` and an `availabilityNote`.
- `get_league_teams`: `waiverRank`, ESPN's `transactionCounter`, and `acquisitionsThisMatchup`
  / `acquisitionLimitThisMatchup` / `acquisitionsRemainingThisMatchup`.
- `get_league_settings`: when `matchupLimitPerScoringPeriod` is true the allowance for a
  matchup period is the per-day limit times its length; `effectiveLimitByMatchupPeriod` (6 for
  a six-day opening week, 7 for a normal week, 14 for the All-Star fortnight),
  `effectiveLimitCurrentMatchup`, and the description reads "1 per day (scoring period), so 7
  for matchup period 2 (7 days)". `waiverOrderReset` with a `waiverOrderDescription`.
- Per-slot lock state on rosters: each entry's `lineupLocked`, plus `lockedSlots` and
  `unlockedSlots` ("SLOT: player") for the roster's scoring period.
- `teamAbbrev` on matchup sides and `yourTeamAbbrev` / `opponentTeamAbbrev` on the analysis,
  so a team renamed mid-week can still be identified.

### Fixed
- `acquisitionSettings.waiverProcessTimeLocal` treated ESPN's `waiverProcessHour` as Eastern
  time. Recorded live, a league with hour 8 had every on-waivers player's `waiverProcessDate`
  at 08:00Z (03:00 ET, 02:00 CT), so the hour is UTC; the 1.2.0 conversion reported 07:00 CT.
  `waiverProcessHourTimezone` now says `UTC`, and each free agent's `waiverProcessDateISO` is
  the authoritative time.

### Changed
- `analyze_matchup` / `get_my_current_matchup` for a *future* matchup period now request the
  roster for that period's first scoring period (the lineup as set for that day) instead of
  today's. The stale-entry filter applies to today's and future rosters alike.
- A player with zero attempts now has `ft_pct` / `fg_pct` null even when ESPN sends 0.0 for the
  percentage (the docstring promised null; the code returned 0.0). Attempts are alongside.
- `scripts/record_fixtures.py` also records the transactions view.

### Added (merged in #15)
- Fixture-backed end-to-end tests (`tests/fixtures/`, `tests/test_fixtures_e2e.py`): every
  ESPN request is answered from an ESPN-shaped JSON file and the clock is frozen on the last
  day of a matchup period, so `analyze_matchup`, `get_matchups`, rosters, free agents,
  schedules and settings are exercised through the real request path without the network.
  `scripts/record_fixtures.py` records your own league into `tests/fixtures/recorded/` with
  `members`, owner IDs, every GUID (SWIDs) and every cookie-shaped token stripped, and
  `tests/test_fixture_hygiene.py` scans all fixtures for `espn_s2`, `SWID`, GUIDs and cookie
  tokens on every run.
- `get_player_schedule` tool: games this matchup period and next for arbitrary ESPN player IDs
  (streaming candidates, trade targets), and a `player_ids` parameter on `get_roster_schedule`
  that lists extras next to your roster (`includedInTotals: false`). Both report the
  `thisWeek` / `nextWeek` date windows they counted.
- Injury detail. ESPN's public NBA injury report is fetched once (cached 10 minutes); its
  athlete blocks carry an ID, a player-card link with the ID, or only names, and all three are
  matched (the fantasy player object itself has no injury fields, confirmed live). Each
  player's `injuryDetails` ("Knee - Sprain (left); expected return 2026-11-10. <ESPN note>")
  and `injuryReturnDate` appear on rosters, free agents, search results and in
  `analyze_matchup` lineup warnings. Any `injuryDetails` / `injuries` fields ESPN puts on the
  fantasy player object itself are used first.
- `get_league_settings`: `acquisitionSettings.acquisitionLimitDescription` ("1 acquisition per
  matchup period; no season-long limit."), `scheduleSettings.matchupPeriodsNote` explaining
  that `matchupPeriods` is week-indexed and `matchupPeriodDates` is authoritative, and
  `status.currentMatchupPeriodDates` / `status.latestScoringPeriodDate`.
- `get_league_teams`: `recordType` ("categories" or "matchups") and `recordDescription`, so a
  record in an H2H Each Category league is not misread as matchup wins; `record.overall.ties`.
- `get_team_roster`: `scoringPeriodId` and `scoringPeriodDate` say which day the roster is
  for, `lineupLocked` whether that day's lineup can still be changed, and a `note` points at
  `scoring_period + 1` for the next day's lineup when it cannot.

### Fixed
- `analyze_matchup` still crashed for a matchup that has not started. Live data shows ESPN
  sends `cumulativeScore: {wins: 0, losses: 0, ties: 0, scoreByStat: null}`, a non-null object
  with a null inside, which the earlier null-safety pass (and its fixture) did not cover. The
  percentage-category lookups now treat a null `scoreByStat` (and null entries in it) as empty,
  and the fixture carries the live shape.
- `rosterSettings.positionLimitNames` was off by one. Recorded live, `positionLimits` is keyed
  by defaultPositionId (1=PG ... 5=C, plus an unused key 0); a league with a maximum of 4
  centers returns `{"5": 4}`. The 1.2.0 note claiming keys 2-6 was wrong, and the limit was
  reported on PF.
- Free agents all showed `percentOwned: 0.0`. ESPN nests ownership under
  `players[].player.ownership`; the code read `players[].ownership`, which does not exist.
  Affects `get_free_agents`, `get_trending_players` and `search_players`.
- `get_my_current_matchup` dropped every stat when `verbose=False`. Rosters now keep the
  per-game averages `get_team_roster` returns (plus injury details and today's game); only
  the season `totals` block needs `verbose=True`.
- `gamesPlayed` was 0 for players with a full stat line: ESPN sometimes omits stat 42. It is
  now derived from season totals / per-game averages, and `null` (not 0) when unknown.
- `ft_pct` / `fg_pct` were `null` for players with games played: a 0.0 percentage from ESPN was
  treated as missing, and a missing percentage key was never computed. Percentages now come
  from ESPN's value when present, else from made / attempted (stat IDs 13-16); per-game `fgm`,
  `fga`, `ftm`, `fta` are returned alongside, so a null FT% always comes with `fta: 0`.
- Rosters listed players ESPN still had under the team but who had been dropped after their
  slot locked (`onTeamId` 0 or another team). Today's roster now excludes them and names them
  in `staleEntriesRemoved`; a roster requested for an explicit past scoring period is kept as
  stored, since `onTeamId` is always the player's current team.
- `get_my_current_matchup` / `analyze_matchup` no longer send `scoringPeriodId` for the current
  or a future week (ESPN's default is today), so the stale-entry filter applies to the rosters
  they analyse. A past week still requests its final day.
- `analyze_matchup` (and `get_matchups`) crashed with `'NoneType' object has no attribute 'get'`
  for a matchup period that had not started: ESPN sends explicit nulls (`cumulativeScore: null`,
  sometimes a null side) rather than omitting keys. Every nested lookup now treats null as empty.
- `get_matchups` took a `scoring_period` argument that was really a matchup period, and also sent
  it to ESPN as a scoring-period (day) index. Renamed to `matchup_period`; the day index is no
  longer sent. Rosters inside `get_my_current_matchup`/`analyze_matchup` are today's for the
  current or a future week and the final day's for a past week, instead of a per-week guess.
- `get_roster_schedule` silently dropped players not on an NBA roster; they are now listed with
  zero games, team `FA`, and a note, and are excluded from the average.

## [1.2.0] - 2026-10-26

### Fixed
- Lineup slot 7 was labelled UTIL. Live data confirmed UTIL is slot 11; slots 7-10 are named
  SG/SF, G/F, PF/C, F/C from the order of ESPN's roster-settings table (unverified by data, as no
  league seen uses them). `scripts/verify_live.py` prints raw slot IDs beside names.
- `rosterSettings.positionLimitNames` uses ESPN's actual key scheme for position limits, which is
  one higher than player position IDs (2=PG ... 6=C), confirmed against a league UI showing a
  maximum of 4 centers.

### Added
- `get_league_settings` is easier to read correctly: `scheduleSettings.matchupPeriodDates` gives
  each matchup period's first and last calendar day (the raw `matchupPeriods` is week-indexed and
  was being misread as daily), `rosterSettings.positionLimitNames` keys the position limits by
  name, and `acquisitionSettings.waiverProcessTimeLocal` converts ESPN's Eastern-time waiver hour
  to `MY_TIMEZONE`.

### Removed
- The legacy low-level `espn_fantasy_basketball_mcp/server.py`, unused since the FastMCP entry
  point replaced it.

### Changed
- `client.py` split: matchup analysis moved to `analysis.py`, calendar math to `dates.py`, name
  matching to `search.py`, and all ID-to-name tables and thresholds to `constants.py`. The client
  class keeps thin aliases to every helper, so its public and test-facing API is unchanged.
- Dependabot keeps the GitHub Actions used by CI current (weekly, grouped).
- Coverage gate raised to 70%.

### Fixed
- Draft tools no longer assume a 12-team, $200, 13-spot league. Budget comes from
  `draftSettings.auctionBudget`, roster size from `rosterSettings.lineupSlotCounts` (IR excluded),
  and the team on the clock from `draftSettings.pickOrder` (auction nominations cycle; snake
  drafts reverse in even rounds). `TeamDraftSummary` reports `budget`, `rosterSize`,
  `remainingSlots`, `draftType`, and real `positionCounts`; league settings expose
  `draftSettings` and `rosterSettings.rosterSize`. The bid reserve now keeps $1 per *other*
  unfilled slot rather than one too many.
- `get_available_players` and `get_trending_players` send the `x-fantasy-filter` header (free
  agents only, sorted by ESPN draft rank / ownership) instead of receiving ESPN's arbitrary
  default slice. Trending players are ranked by ownership change before the limit is applied.

### Changed
- Matchup period dates are now derived from ESPN's own data instead of 7-day weeks counted
  from a Lakers game: opening night comes from the daily scoring-period counter
  (`status.latestScoringPeriod` is today's period), and each period's length in weeks from
  `scheduleSettings.matchupPeriods` (week-indexed; a two-week All-Star period has two entries).
  A six-day opening week and multi-week periods are now measured correctly in `analyze_matchup`
  and `get_roster_schedule`. `get_roster_schedule`'s `scoring_period` parameter is renamed
  `matchup_period`, which is what it always was.

### Added
- New tool `search_players`: find ESPN player IDs by name. Forgiving matching (surname only,
  partial first names, accents, typos) over ESPN's league-independent active player list, cached
  6 hours; optionally reports whether each match is a free agent in your league or which fantasy
  team owns them. Every tool that takes a `player_id` now has a way to get one.
- `get_player_stats` (and everything built on it) now returns per-game `fieldGoalsMade`,
  `fieldGoalsAttempted`, `freeThrowsMade`, and `freeThrowsAttempted` from ESPN stat IDs 13–16.
  `analyze_matchup` uses them to project FG% and FT% as made/attempted; the points-based estimate
  is now only a fallback when ESPN has no projection for a player.
- `analyze_matchup` is availability-aware. Players who are OUT, suspended, in the IR slot, or
  not on an NBA roster (`FA`) contribute no games to projections and are never recommended;
  DOUBTFUL players count for half. New fields: `yourExpectedGames`/`opponentExpectedGames`,
  per-player `availability` and `expectedGames`, and `lineupWarnings` naming starters who cannot
  play or whose status should be checked before tip-off. The games-edge strategy note now uses
  expected games.

### Changed
- ESPN responses are cached in memory, process-wide, with per-endpoint lifetimes (NBA team
  schedules 6h, league settings 10m, team list 5m, scoreboard 60s, live data 15s). Concurrent
  identical requests share one fetch; errors are never cached. `ESPN_MCP_DISABLE_CACHE=1` turns
  it off. Rosters, roster schedules, and player stats inside a matchup analysis are now fetched
  concurrently. A live `analyze_matchup` run went from about 107 requests to a handful.

### Fixed
- The default season is now computed from today's date instead of being hard-coded to 2025.
  ESPN labels a season by the year it ends in, so October–December map to the next year.
  `ESPN_YEAR` still overrides.
- Players on the Warriors, Jazz, and Wizards never received `todaysGame`: the scoreboard feed's
  abbreviations (GS, UTAH, WSH) were normalized to one spelling while the static proTeamId map
  used another. All abbreviations now go through one canonical set (GSW, NOP, NYK, SAS, UTA,
  WAS, ...), including those in `get_player_schedule`.
- `analyze_matchup` for the current week no longer double counts games already played:
  projections, `yourGamesRemaining`/`opponentGamesRemaining`, and per-player `gamesRemaining`
  now count only games that have not tipped off yet and that fall inside the matchup period.
  (The roster schedule deliberately spans an extra week for `gamesNextWeek`; those games were
  previously being projected into the current matchup.) `PlayerScheduleGame` gains
  `datetimeISO` so tip-off time is available.
- `analyze_matchup` compared FG% and FT% against 0.45/0.40 while `PlayerStats` stores
  percentages on a 0–100 scale, so every player counted as a good shooter. Thresholds are now
  48/43 for FG% and 80/70 for FT%.
- CI is green again: 5 stale tests updated to the current tool signatures and batched player-stats call,
  20 mypy errors resolved, ruff lint and formatting applied.
- Tools that act on your team (`get_team_roster`, `should_i_bid`, `who_should_i_target_next`,
  `analyze_my_draft_strategy`) now raise a clear `team_id is required` error instead of passing `None`
  to the ESPN client.
- `get_matchups` no longer fetches league settings twice.

### Added
- Players with no NBA team (ESPN `proTeamId` 0, shown as "FA" in the ESPN UI) now get
  `proTeamAbbrev` "FA" instead of null, so an unsigned player sitting in a lineup slot is visible.
- `scripts/verify_live.py`: read-only PASS/FAIL verification against your real league (season,
  today's-game lookups, current-week matchup projections). Reads credentials from the
  environment or, when unset, from your Claude Desktop config. `.env.example` as an alternative.

### Changed
- CI runs on every branch, installs from `uv.lock`, checks formatting, type-checks the server entry
  point, and runs with read-only repository permissions. The Codecov upload step was removed.
- Coverage gate lowered from 80% to 40% as a ratchet, because the 2025 feature work had no tests;
  raised to 55% with the regression tests below.
- README documents all 19 tools, the `ESPN_YEAR` convention, and the CI setup. The badge now points
  at this repository.
- `uv.lock` and `.python-version` are no longer gitignored (they were already tracked).

## [1.1.0] - 2025-12-21 (branch `mcp-improvements`, merged to main 2026-10-25)
- New tools: `get_league_settings`, `get_team_season_stats`, `get_my_current_matchup`,
  `analyze_matchup`, `get_roster_schedule`.
- Corrected ESPN stat ID mapping (1=BLK, 2=STL, 3=AST, 6=REB) and stat split IDs so `last_7`,
  `last_15`, `last_30`, and `projections` return the right data.
- `x-fantasy-filter` sent as a request header; free agents filtered with ESPN's `FREEAGENT`/`WAIVERS`
  status; `get_player_stats` accepts a list of IDs and makes one request.
- Human-readable position, lineup slot, pro team, and scoring category names; ISO timestamps in the
  `MY_TIMEZONE` timezone; today's game attached to roster entries; accurate injury status.
- HTTPS enforced, 30s request timeout, input validation, generic error messages, security notes in README.
- Compiled `.pyc` files removed from version control.

## [1.0.0] - 2025-09-12
- Initial release
- ESPN Fantasy Basketball API integration
- Live draft assistant tools
- Comprehensive test suite
