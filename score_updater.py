"""
Service to automatically fetch and update bowl game scores from ESPN API.
"""

import re
import requests
import threading
from datetime import datetime
from models import db, Bowl
import logging

logger = logging.getLogger(__name__)


class ScoreUpdater:
    """Fetches college football scores from ESPN and updates bowl games."""

    ESPN_API_BASE = "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard"

    def __init__(self, app=None):
        self.app = app
        # update_scores (scheduler thread, admin button) and apply_games
        # (WebSocket listener thread) must not write at the same time.
        self._lock = threading.Lock()
        # What is happening right now in each game in progress, by bowl id:
        # {'clock': 'Q3 8:42', 'down': '2nd & 7 at TENN 34',
        #  'possession': 'favored' | 'opponent' | None, 'red_zone': bool,
        #  'field': what the pop-up field view draws, see _field_view}.
        # Kept in memory only: it is refilled from ESPN within seconds of a
        # restart and is worthless once the game ends.
        self.live = {}

    def _active_bowls(self):
        """Bowls that have kicked off and aren't finished or canceled."""
        return Bowl.query.filter(
            Bowl.status.in_(['not_started', 'in_progress']),
            Bowl.datetime_utc <= datetime.utcnow()
        ).all()

    def update_scores(self):
        """Fetch latest scores from ESPN and update all bowl games."""
        if not self.app:
            logger.error("ScoreUpdater not initialized with Flask app")
            return

        with self._lock, self.app.app_context():
            try:
                active_bowls = self._active_bowls()

                if not active_bowls:
                    logger.info("No active bowl games to update")
                    return

                # Fetch the postseason scoreboard
                espn_games = self._fetch_espn_games(active_bowls)

                if not espn_games:
                    logger.warning("No games returned from ESPN API")
                    return

                # Match and update each bowl
                updated_count = 0
                for bowl in active_bowls:
                    if self._update_bowl_from_espn(bowl, espn_games):
                        updated_count += 1

                db.session.commit()
                logger.info(f"Updated {updated_count} bowl game(s)")

            except Exception as e:
                logger.error(f"Error updating scores: {e}")
                db.session.rollback()

    def apply_games(self, espn_games):
        """Update bowls from games pushed by the WebSocket listener.

        espn_games has the shape of the REST scoreboard's events.
        """
        if not self.app or not espn_games:
            return

        with self._lock, self.app.app_context():
            try:
                updated_count = 0
                for bowl in self._active_bowls():
                    if self._update_bowl_from_espn(bowl, espn_games):
                        updated_count += 1
                db.session.commit()
                if updated_count:
                    logger.info(f"Live update: {updated_count} bowl game(s)")
            except Exception as e:
                logger.error(f"Error applying live scores: {e}")
                db.session.rollback()

    def _fetch_espn_games(self, bowls):
        """Fetch the whole FBS postseason from ESPN for the season of the active bowls."""
        if not bowls:
            return []

        # ESPN rejects date ranges (dates=YYYYMMDD-YYYYMMDD) with HTTP 400, so
        # ask for the whole postseason instead, as fetch_bowl_odds.py does.
        # The season is named for the year it starts in: January games belong
        # to the previous year's season.
        first = min(bowl.datetime_utc for bowl in bowls)
        season = first.year if first.month >= 7 else first.year - 1

        try:
            url = f"{self.ESPN_API_BASE}?dates={season}&seasontype=3&groups=80&limit=300"
            logger.info(f"Fetching ESPN data from: {url}")

            response = requests.get(url, timeout=20)
            response.raise_for_status()

            data = response.json()
            return data.get('events', [])

        except requests.RequestException as e:
            logger.error(f"Failed to fetch ESPN data: {e}")
            return []

    def _update_bowl_from_espn(self, bowl, espn_games):
        """Update a single bowl game from ESPN data."""
        # Try to find matching ESPN game
        espn_game = self._find_matching_game(bowl, espn_games)

        if not espn_game:
            logger.debug(f"No ESPN match found for {bowl.name}")
            return False

        try:
            # Extract game data
            competitions = espn_game.get('competitions', [])
            if not competitions:
                return False

            competition = competitions[0]
            competitors = competition.get('competitors', [])

            if len(competitors) != 2:
                return False

            # Get status
            status_type = competition.get('status', {}).get('type', {})

            # Map ESPN status to our status
            new_status = self._map_espn_status(
                status_type.get('name', ''),
                state=status_type.get('state', ''),
                completed=bool(status_type.get('completed')),
            )

            # Extract scores
            team_scores = {}
            for competitor in competitors:
                team_name = competitor.get('team', {}).get('displayName', '')
                score = competitor.get('score')
                if score not in (None, ''):   # the live feed sends '' before kickoff
                    team_scores[team_name] = int(score)

            # Match teams to favored/opponent
            favored_score = None
            opponent_score = None

            # Try to match by team names (fuzzy matching)
            for team_name, score in team_scores.items():
                if self._teams_match(team_name, bowl.favored_team):
                    favored_score = score
                elif self._teams_match(team_name, bowl.opponent):
                    opponent_score = score

            # Update bowl if we have valid data
            if favored_score is not None and opponent_score is not None:
                before = (bowl.favored_team_score, bowl.opponent_score, bowl.status)
                bowl.favored_team_score = favored_score
                bowl.opponent_score = opponent_score

                # Only update status if the transition is valid (forward-only)
                if self._is_valid_status_transition(bowl.status, new_status):
                    bowl.status = new_status
                else:
                    logger.warning(f"Skipped invalid status transition for {bowl.name}: {bowl.status} -> {new_status}")

                # The clock and down change far more often than the score, so
                # only a change of score or status is worth a log line.
                if before != (favored_score, opponent_score, bowl.status):
                    logger.info(f"Updated {bowl.name}: {bowl.favored_team} {favored_score} vs {bowl.opponent} {opponent_score} ({bowl.status})")

                if bowl.status == 'in_progress' and new_status == 'in_progress':
                    self.live[bowl.id] = self._live_details(bowl, competition)
                else:
                    self.live.pop(bowl.id, None)

                return True

            return False

        except Exception as e:
            logger.error(f"Error updating {bowl.name}: {e}")
            return False

    def _live_details(self, bowl, competition):
        """Clock, down and possession for a game in progress (see self.live)."""
        status = competition.get('status') or {}
        status_name = (status.get('type') or {}).get('name') or ''
        period = status.get('period') or 0
        clock = status.get('displayClock') or ''
        if 'HALFTIME' in status_name:
            clock_text = 'Halftime'
        elif 'END_PERIOD' in status_name:
            clock_text = f'End Q{period}' if period <= 4 else 'End OT'
        elif period > 4:
            clock_text = 'OT'
        elif period:
            clock_text = f'Q{period} {clock}'.strip()
        else:
            clock_text = ''

        situation = competition.get('situation') or {}
        down = situation.get('downDistanceText') or situation.get('shortDownDistanceText') or ''

        # 'possession' is the id of the team with the ball. Between drives
        # (after a score, say) ESPN drops the down text but can leave the
        # last drive's possession and red-zone flag behind, so both count
        # only while there is a down to go with them.
        possession = None
        team_id = str(situation.get('possession') or '') if down else ''
        if team_id:
            for competitor in competition.get('competitors', []):
                team = competitor.get('team') or {}
                if str(competitor.get('id') or team.get('id') or '') != team_id:
                    continue
                name = team.get('displayName', '')
                if self._teams_match(name, bowl.favored_team):
                    possession = 'favored'
                elif self._teams_match(name, bowl.opponent):
                    possession = 'opponent'

        return {
            'clock': clock_text,
            'down': down,
            'possession': possession,
            'red_zone': bool(down and situation.get('isRedZone')),
            'field': self._field_view(bowl, competition, bool(down)),
        }

    def _field_view(self, bowl, competition, has_down):
        """What the pop-up field view needs, or None when ESPN doesn't say
        which team is home and which is away.

        Positions are yards from the away team's goal line, 0 to 100: the
        field is drawn with the away team's end zone on the left. 'ball' and
        'first_down' are None between drives, and 'first_down' is also None
        when it is goal to go.
        """
        situation = competition.get('situation') or {}
        sides = {}
        for competitor in competition.get('competitors', []):
            team = competitor.get('team') or {}
            side = competitor.get('homeAway')
            if side not in ('home', 'away'):
                return None
            name = team.get('displayName', '')
            if self._teams_match(name, bowl.favored_team):
                ours, score = bowl.favored_team, bowl.favored_team_score
            elif self._teams_match(name, bowl.opponent):
                ours, score = bowl.opponent, bowl.opponent_score
            else:
                ours, score = name, None
            color = str(team.get('color') or '')
            sides[side] = {
                'id': str(competitor.get('id') or team.get('id') or ''),
                'name': ours,
                'abbr': str(team.get('abbreviation') or '')[:6],
                'color': '#' + color if re.fullmatch(r'[0-9a-fA-F]{6}', color) else None,
                'score': score,
                'timeouts': self._whole(situation.get(side + 'Timeouts'), 0, 3),
                'has_ball': False,
            }
        if len(sides) != 2:
            return None

        ball = first_down = None
        offense = None
        if has_down:
            team_id = str(situation.get('possession') or '')
            offense = next((s for s in ('home', 'away') if team_id and sides[s]['id'] == team_id), None)
            ball = self._ball_position(situation, sides)
        if offense and ball is not None:
            sides[offense]['has_ball'] = True
            distance = self._whole(situation.get('distance'), 1, 99)
            if distance:
                # The away team attacks the home goal line (100) and vice versa.
                line = ball + distance if offense == 'away' else ball - distance
                if 0 < line < 100:
                    first_down = line
        else:
            ball = None

        last_play = situation.get('lastPlay') or {}
        drive = (last_play.get('drive') or {}).get('description') or ''
        for side in sides.values():
            del side['id']
        return {
            'away': sides['away'],
            'home': sides['home'],
            'ball': ball,
            'first_down': first_down,
            'last_play': str(last_play.get('text') or '')[:300],
            'drive': drive[:60] if ball is not None and not drive.startswith('0 plays') else '',
        }

    @staticmethod
    def _whole(value, low, high):
        """value as an int when it is a whole number from low to high, else None."""
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if low <= number <= high else None

    def _ball_position(self, situation, sides):
        """Yards from the away team's goal line to the ball, or None.

        'possessionText' names the side of the field ("MIA 38"), which needs
        no convention; failing that, 'yardLine' counts from the home team's
        goal line.
        """
        text = str(situation.get('possessionText') or '').strip()
        match = re.fullmatch(r'(?:([A-Za-z&\-\.\' ]+?)\s+)?(\d{1,2})', text)
        if match:
            abbr, yards = match.group(1), int(match.group(2))
            if yards == 50:
                return 50
            if abbr and yards < 50:
                home, away = sides['home']['abbr'].lower(), sides['away']['abbr'].lower()
                if abbr.lower() == away and away != home:
                    return yards
                if abbr.lower() == home and away != home:
                    return 100 - yards
        yard_line = self._whole(situation.get('yardLine'), 0, 100)
        return None if yard_line is None else 100 - yard_line

    def _find_matching_game(self, bowl, espn_games):
        """Find ESPN game that matches the bowl game."""
        for game in espn_games:
            competitions = game.get('competitions', [])
            if not competitions:
                continue

            competition = competitions[0]
            competitors = competition.get('competitors', [])

            if len(competitors) != 2:
                continue

            # Get team names
            team_names = [
                comp.get('team', {}).get('displayName', '')
                for comp in competitors
            ]

            # Check if both teams match
            favored_match = any(self._teams_match(name, bowl.favored_team) for name in team_names)
            opponent_match = any(self._teams_match(name, bowl.opponent) for name in team_names)

            if favored_match and opponent_match:
                return game

        return None

    def _teams_match(self, espn_name, bowl_name):
        """Check if ESPN team name matches bowl team name (fuzzy matching)."""
        # Normalize names for comparison
        espn_normalized = self._normalize_team_name(espn_name)
        bowl_normalized = self._normalize_team_name(bowl_name)

        # Exact match
        if espn_normalized == bowl_normalized:
            return True

        # Check if one contains the other (handles abbreviations)
        if espn_normalized in bowl_normalized or bowl_normalized in espn_normalized:
            return True

        return False

    def _normalize_team_name(self, name):
        """Normalize team name for comparison."""
        # Remove common suffixes and convert to lowercase
        normalized = name.lower()
        normalized = normalized.replace(' football', '')
        normalized = normalized.replace('university', '')
        normalized = normalized.replace('college', '')
        normalized = normalized.strip()
        return normalized

    def _map_espn_status(self, espn_status, state='', completed=False):
        """Map ESPN status to our bowl status.

        espn_status is the status type name (e.g. STATUS_FINAL); state is
        ESPN's coarse 'pre' / 'in' / 'post', which also covers names such as
        STATUS_HALFTIME and STATUS_END_PERIOD.
        """
        espn_status = espn_status.lower()

        if 'cancel' in espn_status or 'postpone' in espn_status:
            return 'canceled'
        elif completed or 'final' in espn_status or 'complete' in espn_status:
            return 'final'
        elif state == 'in' or 'progress' in espn_status or 'live' in espn_status:
            return 'in_progress'
        elif 'scheduled' in espn_status or 'pre' in espn_status:
            return 'not_started'
        elif 'cancel' in espn_status or 'postpone' in espn_status:
            return 'canceled'
        else:
            return 'not_started'

    def _is_valid_status_transition(self, current_status, new_status):
        """Check if a status transition is valid (forward-only)."""
        # Define the status hierarchy (order matters)
        status_order = {
            'not_started': 0,
            'in_progress': 1,
            'final': 2,
            'canceled': 2  # canceled is also a terminal state
        }

        # Allow same status (no change)
        if current_status == new_status:
            return True

        # Only allow forward transitions
        current_level = status_order.get(current_status, 0)
        new_level = status_order.get(new_status, 0)

        return new_level > current_level
