"""
Service to automatically fetch and update bowl game scores from ESPN API.
"""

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
                bowl.favored_team_score = favored_score
                bowl.opponent_score = opponent_score

                # Only update status if the transition is valid (forward-only)
                if self._is_valid_status_transition(bowl.status, new_status):
                    bowl.status = new_status
                    logger.info(f"Updated {bowl.name}: {bowl.favored_team} {favored_score} vs {bowl.opponent} {opponent_score} ({new_status})")
                else:
                    logger.warning(f"Skipped invalid status transition for {bowl.name}: {bowl.status} -> {new_status}")
                    logger.info(f"Updated scores for {bowl.name}: {bowl.favored_team} {favored_score} vs {bowl.opponent} {opponent_score} (status unchanged: {bowl.status})")

                return True

            return False

        except Exception as e:
            logger.error(f"Error updating {bowl.name}: {e}")
            return False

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
