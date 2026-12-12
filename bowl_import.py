"""
Import bowl games from a JSON file (see fetch_bowl_odds.py) into the database.

Each game in the file is matched to an existing bowl by its two teams (either
order), falling back to the bowl name. Matches are updated; unmatched games are
added. Bowls are never deleted.

The file sets the team order: favored_team is the left (away) team and
opponent the right (home) team, with the spread applied to the left team. If
a bowl in the database has its teams the other way round, they are put in the
file's order and every existing pick is flipped, so each participant keeps the
team they chose.

A bowl is left untouched if its game has started or its round is locked, so a
line cannot move under picks that are already final.
"""

import json
from datetime import datetime

from models import db, Bowl, Pick, RoundStatus


def _norm(name):
    return (name or '').strip().lower()


def _find_bowl(game, bowls):
    teams = {_norm(game['favored_team']), _norm(game['opponent'])}
    for bowl in bowls:
        if {_norm(bowl.favored_team), _norm(bowl.opponent)} == teams:
            return bowl
    for bowl in bowls:
        if _norm(bowl.name) == _norm(game['name']):
            return bowl
    return None


def import_bowls(path):
    """Apply the games in `path` to the database. Returns a summary dict."""
    with open(path, encoding='utf-8') as f:
        games = json.load(f)['bowls']

    bowls = Bowl.query.all()
    locked_rounds = {rs.round_name for rs in RoundStatus.query.filter_by(is_locked=True)}
    summary = {'added': [], 'updated': [], 'unchanged': [], 'skipped': [], 'reordered': []}

    for game in games:
        fields = {
            'name': game['name'],
            'datetime_utc': datetime.fromisoformat(game['datetime_utc']),
            'round': game.get('round', 'first_round'),
            'favored_team': game['favored_team'],
            'opponent': game['opponent'],
            'spread': float(game['spread']),
            'tv_channel': game.get('tv_channel'),
        }
        bowl = _find_bowl(game, bowls)

        if bowl is None:
            bowl = Bowl(**fields)
            db.session.add(bowl)
            bowls.append(bowl)
            summary['added'].append(bowl.name)
            continue

        if bowl.status != 'not_started' or bowl.round in locked_rounds:
            summary['skipped'].append(bowl.name)
            continue

        if _norm(bowl.favored_team) == _norm(game['opponent']):
            # Teams stored in the other order: swap them and keep every
            # participant on the team they picked.
            for pick in Pick.query.filter_by(bowl_id=bowl.id):
                pick.picked_team = 'opponent' if pick.picked_team == 'favored' else 'favored'
            if bowl.favored_team_score is not None or bowl.opponent_score is not None:
                bowl.favored_team_score, bowl.opponent_score = bowl.opponent_score, bowl.favored_team_score
            summary['reordered'].append(bowl.name)

        changed = False
        for key, value in fields.items():
            if getattr(bowl, key) != value:
                setattr(bowl, key, value)
                changed = True
        summary['updated' if changed else 'unchanged'].append(bowl.name)

    db.session.commit()
    return summary
