from flask import Flask, request, redirect, url_for, session, flash, jsonify, send_file, Response, g
from flask import render_template as flask_render_template
from flask_wtf.csrf import CSRFProtect, generate_csrf
from models import db, Bowl, Participant, Pick, Settings, RoundStatus, SiteOption
import skins
from config import Config
from functools import wraps
from datetime import datetime, timezone, timedelta
from jinja2 import Template
import random
import os
import requests
import re
import subprocess
import tempfile
import shutil
from email_validator import validate_email, EmailNotValidError
from apscheduler.schedulers.background import BackgroundScheduler
from score_updater import ScoreUpdater
try:
    from score_listener import FastcastListener
except ImportError:  # websockets not installed: fall back to polling only
    FastcastListener = None
from bowl_import import import_bowls
import logging
import atexit
import hmac
import signal
import threading

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config.from_object(Config)
db.init_app(app)
csrf = CSRFProtect(app)

# Initialize score updater
score_updater = ScoreUpdater(app)

# Live scores: ESPN pushes score changes over a WebSocket and the listener
# applies them as they arrive. See score_listener.py.
if FastcastListener is not None:
    score_listener = FastcastListener(score_updater.apply_games)
    score_listener.start()
else:
    logger.warning("websockets is not installed; scores update by polling only")

# Safety net for the live feed (which is undocumented and could stop working):
# poll ESPN's scoreboard API every 5 minutes as well.
scheduler = BackgroundScheduler()
scheduler.add_job(
    func=score_updater.update_scores,
    trigger='interval',
    minutes=5,
    id='score_update_job',
    name='Update bowl game scores every 5 minutes',
    replace_existing=True
)
scheduler.start()

# Shut down the scheduler when the app exits
atexit.register(lambda: scheduler.shutdown())


# Input validation helpers
def validate_string_length(value, field_name, max_length):
    """Validate string length and return sanitized value"""
    if not value:
        return None
    value = str(value).strip()
    if len(value) > max_length:
        raise ValueError(f"{field_name} must be {max_length} characters or less")
    return value if value else None


def validate_and_sanitize_email(email):
    """Validate email format and sanitize"""
    if not email:
        return None
    email = str(email).strip()
    if not email:
        return None
    try:
        # Validate email format
        validated = validate_email(email, check_deliverability=False)
        return validated.normalized
    except EmailNotValidError as e:
        raise ValueError(f"Invalid email address: {str(e)}")


def sanitize_name(name):
    """Remove newlines and control characters from names to prevent header injection"""
    if not name:
        return name
    # Remove newlines, carriage returns, and other control characters
    name = re.sub(r'[\r\n\t\x00-\x1f\x7f-\x9f]', '', str(name))
    return name.strip()


# Skins (see skins.py and CUSTOMIZING.md)
@app.before_request
def remember_skin_preview():
    """?skin=<name> previews a skin for this visitor only; ?skin=default stops."""
    name = request.args.get('skin')
    if name is not None:
        if skins.is_skin(name):
            session['skin_preview'] = name
        else:
            session.pop('skin_preview', None)


def current_skin():
    """The skin for this request: the visitor's preview, else the skin of the day."""
    if 'skin' not in g:
        preview = session.get('skin_preview')
        if skins.is_skin(preview):
            g.skin = preview
        else:
            g.skin = skins.skin_for_day(SiteOption.get('skin'), SiteOption.get('skin_rotation'))
    return g.skin


def render_template(name, **context):
    """Render a page, preferring the current skin's own version when it has one."""
    skin = current_skin()
    names = [f'skins/{skin}/{name}', name] if skin else name
    return flask_render_template(names, **context)


@app.context_processor
def inject_skin():
    skin = current_skin()
    return dict(skin=skin, skin_is_preview=bool(skin) and session.get('skin_preview') == skin)


@app.context_processor
def inject_current_user():
    """Make current participant available to all templates"""
    participant = None
    if 'participant_id' in session:
        participant = Participant.query.get(session['participant_id'])

    # Also inject test mode status
    settings = Settings.get_instance()
    test_mode = settings.override_datetime is not None

    return dict(current_user=participant, test_mode=test_mode, test_datetime=settings.override_datetime)


def get_current_datetime():
    """Get current datetime, or override if set (for testing)"""
    settings = Settings.get_instance()
    if settings.override_datetime:
        return settings.override_datetime
    return datetime.now(timezone.utc).replace(tzinfo=None)


# Authentication decorator
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'participant_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'participant_id' not in session:
            return redirect(url_for('login'))
        participant = Participant.query.get(session['participant_id'])
        if not participant or not participant.is_admin:
            flash('Admin access required', 'error')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated_function


def get_current_participant():
    """Get the currently logged in participant"""
    if 'participant_id' in session:
        return Participant.query.get(session['participant_id'])
    return None


def is_game_locked(bowl):
    """Check if a specific game is locked (game has started)"""
    return get_current_datetime() >= bowl.datetime_utc


def get_unlocked_bowls():
    """Get all bowls from unlocked rounds where games haven't started"""
    current_time = get_current_datetime()

    # Get unlocked round names
    unlocked_rounds = RoundStatus.query.filter_by(is_locked=False).all()
    unlocked_round_names = [r.round_name for r in unlocked_rounds]

    if not unlocked_round_names:
        return []

    # Return bowls from unlocked rounds that haven't started yet
    return Bowl.query.filter(
        Bowl.round.in_(unlocked_round_names),
        Bowl.datetime_utc > current_time
    ).order_by(Bowl.datetime_utc).all()


def get_locked_bowls():
    """Get all bowls that are locked (either in locked rounds OR games have started)"""
    current_time = get_current_datetime()

    # Get locked round names
    locked_rounds = RoundStatus.query.filter_by(is_locked=True).all()
    locked_round_names = [r.round_name for r in locked_rounds]

    # Return bowls that are either in locked rounds OR have started
    if locked_round_names:
        return Bowl.query.filter(
            db.or_(
                Bowl.round.in_(locked_round_names),
                Bowl.datetime_utc <= current_time
            )
        ).order_by(Bowl.datetime_utc).all()
    else:
        # No locked rounds, just return games that have started
        return Bowl.query.filter(Bowl.datetime_utc <= current_time).order_by(Bowl.datetime_utc).all()


def get_unlocked_rounds():
    """Get list of round names that are unlocked in RoundStatus"""
    unlocked_statuses = RoundStatus.query.filter_by(is_locked=False).all()
    return [rs.round_name for rs in unlocked_statuses]


def is_round_complete_for_participant(participant, round_name):
    """Check if participant has made picks for all games in an unlocked round that haven't started"""
    # First check if the round is even unlocked
    round_status = RoundStatus.query.filter_by(round_name=round_name).first()
    if not round_status or round_status.is_locked:
        return True  # Round is locked, so we don't care about completion

    # Get games in this unlocked round that haven't started yet
    unlocked_in_round = Bowl.query.filter(
        Bowl.round == round_name,
        Bowl.datetime_utc > get_current_datetime()
    ).all()

    if not unlocked_in_round:
        return True  # No games in this round that need picks

    # Check if participant has picks for all games
    for bowl in unlocked_in_round:
        pick = Pick.query.filter_by(
            participant_id=participant.id,
            bowl_id=bowl.id
        ).first()
        if not pick:
            return False

    return True


def has_picks_in_any_unlocked_round(participant):
    """Check if participant has at least one complete round of unlocked picks"""
    unlocked_rounds = get_unlocked_rounds()

    if not unlocked_rounds:
        # No unlocked games - check if they had picks in ANY round
        return len(participant.picks) > 0

    # Check if they completed at least one unlocked round
    for round_name in unlocked_rounds:
        if is_round_complete_for_participant(participant, round_name):
            return True

    return False


def calculate_scores():
    """
    Calculate scores for all active participants for all bowls.
    Returns a dict: {participant_id: {bowl_id: score, 'total': total_score}}
    """
    participants = Participant.query.filter_by(is_active=True).all()
    bowls = Bowl.query.order_by(Bowl.datetime_utc).all()

    scores = {}
    for participant in participants:
        scores[participant.id] = {'total': 0}

    for bowl in bowls:
        winner = bowl.get_winner()

        # Skip if game not finished or is a push
        if winner is None:
            for participant in participants:
                scores[participant.id][bowl.id] = 0
            continue

        if winner == 'push':
            for participant in participants:
                scores[participant.id][bowl.id] = 0
            continue

        # Get all picks for this bowl
        picks_for_bowl = Pick.query.filter_by(bowl_id=bowl.id).all()
        pick_dict = {pick.participant_id: pick.picked_team for pick in picks_for_bowl}

        # Count winners and losers
        winners = []
        losers = []
        for participant in participants:
            picked = pick_dict.get(participant.id)
            if picked == winner:
                winners.append(participant.id)
            elif picked:  # They picked but picked wrong
                losers.append(participant.id)
            # If they didn't pick, they don't participate in this game

        num_winners = len(winners)
        num_losers = len(losers)

        # Calculate scores
        for participant in participants:
            if participant.id in winners:
                score = num_losers  # Each winner gets +1 for each loser
                scores[participant.id][bowl.id] = score
                scores[participant.id]['total'] += score
            elif participant.id in losers:
                score = -num_winners  # Each loser gets -1 for each winner
                scores[participant.id][bowl.id] = score
                scores[participant.id]['total'] += score
            else:
                scores[participant.id][bowl.id] = 0

    return scores


# Routes
@app.route('/')
def index():
    """Home page - redirect to scoreboard"""
    return redirect(url_for('scoreboard'))


@app.before_request
def keep_login_across_browser_restarts():
    """Upgrade logins made before sessions were permanent."""
    if 'participant_id' in session and not session.permanent:
        session.permanent = True


@app.before_request
def give_login_its_form_token():
    """Put the CSRF token in a logged-in session on its first request.

    Otherwise the token is first saved by the first page that shows a form,
    and the reply to a background request already under way (the scoreboard
    refresh, the field view) can put back the older cookie without it. The
    form then fails with "The CSRF session token is missing."
    """
    if 'participant_id' in session:
        generate_csrf()


@app.route('/login', methods=['GET', 'POST'])
def login():
    """Login using invite token"""
    # Check for token in URL query parameter first
    token_from_url = request.args.get('token', '').strip()
    if token_from_url:
        participant = Participant.query.filter_by(invite_token=token_from_url).first()
        if participant:
            session['participant_id'] = participant.id
            session.permanent = True
            flash(f'Welcome, {participant.get_display_name()}!', 'success')
            # Redirect to scoreboard if no unlocked games, otherwise to picks page
            if len(get_unlocked_bowls()) == 0:
                return redirect(url_for('scoreboard'))
            return redirect(url_for('picks'))
        else:
            flash('Invalid invite token', 'error')

    if request.method == 'POST':
        token = request.form.get('token', '').strip()
        participant = Participant.query.filter_by(invite_token=token).first()

        if participant:
            session['participant_id'] = participant.id
            session.permanent = True
            flash(f'Welcome, {participant.get_display_name()}!', 'success')
            # Redirect to scoreboard if no unlocked games, otherwise to picks page
            if len(get_unlocked_bowls()) == 0:
                return redirect(url_for('scoreboard'))
            return redirect(url_for('picks'))
        else:
            flash('Invalid invite token', 'error')

    return render_template('login.html')


@app.route('/logout')
def logout():
    """Logout"""
    session.pop('participant_id', None)
    flash('You have been logged out', 'info')
    return redirect(url_for('login'))


@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    """Edit participant profile"""
    participant = get_current_participant()

    if request.method == 'POST':
        try:
            # Validate and update participant info
            name = validate_string_length(request.form.get('name'), 'Name', 100)
            if not name:
                flash('Name is required', 'error')
                return redirect(url_for('profile'))

            nickname = validate_string_length(request.form.get('nickname'), 'Nickname', 50)
            email = validate_and_sanitize_email(request.form.get('email'))

            participant.name = sanitize_name(name)
            participant.nickname = sanitize_name(nickname) if nickname else None
            participant.email = email

            db.session.commit()
            flash('Your profile has been updated!', 'success')
            return redirect(url_for('profile'))
        except ValueError as e:
            flash(str(e), 'error')
            return redirect(url_for('profile'))

    return render_template('profile.html', participant=participant)


@app.route('/picks', methods=['GET'])
@login_required
def picks():
    """Entry form for participants to make their picks"""
    participant = get_current_participant()

    # Get ONLY unlocked bowls (games that haven't started yet)
    bowls = get_unlocked_bowls()

    # Get current picks
    current_picks = {}
    for pick in participant.picks:
        current_picks[pick.bowl_id] = pick.picked_team

    # Check if all unlocked picks are made
    all_picks_made = len([b for b in bowls if b.id in current_picks]) == len(bowls)

    # Check if there are any unlocked games at all
    has_unlocked_games = len(bowls) > 0

    return render_template('picks.html',
                           participant=participant,
                           bowls=bowls,
                           current_picks=current_picks,
                           all_picks_made=all_picks_made,
                           has_unlocked_games=has_unlocked_games)


@app.route('/api/save-pick', methods=['POST'])
@login_required
def save_pick():
    """Auto-save a single pick"""
    participant = get_current_participant()

    data = request.get_json()
    bowl_id = data.get('bowl_id')
    picked_team = data.get('picked_team')

    if not bowl_id or picked_team not in ['favored', 'opponent']:
        return jsonify({'success': False, 'error': 'Invalid data'}), 400

    # Validate bowl exists
    bowl = Bowl.query.get(bowl_id)
    if not bowl:
        return jsonify({'success': False, 'error': 'Bowl game not found'}), 404

    # Check if THIS SPECIFIC GAME is locked
    if is_game_locked(bowl):
        return jsonify({'success': False, 'error': 'This game has already started'}), 400

    # Update or create pick
    existing_pick = Pick.query.filter_by(
        participant_id=participant.id,
        bowl_id=bowl_id
    ).first()

    if existing_pick:
        existing_pick.picked_team = picked_team
    else:
        new_pick = Pick(
            participant_id=participant.id,
            bowl_id=bowl_id,
            picked_team=picked_team
        )
        db.session.add(new_pick)

    # Update is_active based on whether they've completed picks for any unlocked round
    participant.is_active = has_picks_in_any_unlocked_round(participant)

    db.session.commit()

    # Get counts for UI update
    unlocked_bowls = get_unlocked_bowls()
    total_unlocked = len(unlocked_bowls)
    total_unlocked_picks = len([b for b in unlocked_bowls if b.id in [p.bowl_id for p in participant.picks]])

    return jsonify({
        'success': True,
        'is_active': participant.is_active,
        'total_picks': total_unlocked_picks,
        'total_bowls': total_unlocked
    })


@app.route('/api/clear-picks', methods=['POST'])
@login_required
def clear_picks():
    """Clear all picks for unlocked games"""
    participant = get_current_participant()

    # Get unlocked bowls
    unlocked_bowls = get_unlocked_bowls()
    unlocked_bowl_ids = [b.id for b in unlocked_bowls]

    if not unlocked_bowl_ids:
        return jsonify({'success': False, 'error': 'No unlocked games to clear'}), 400

    # Delete picks for unlocked games only
    Pick.query.filter(
        Pick.participant_id == participant.id,
        Pick.bowl_id.in_(unlocked_bowl_ids)
    ).delete(synchronize_session=False)

    # Update is_active
    participant.is_active = has_picks_in_any_unlocked_round(participant)

    db.session.commit()

    return jsonify({'success': True})


@app.route('/api/randomize-picks', methods=['POST'])
@login_required
def randomize_picks():
    """Randomize all remaining picks for unlocked games"""
    participant = get_current_participant()

    # Get unlocked bowls only
    unlocked_bowls = get_unlocked_bowls()

    if not unlocked_bowls:
        return jsonify({'success': False, 'error': 'No unlocked games available'}), 400

    # Get current picks
    current_picks = {pick.bowl_id: pick for pick in participant.picks}

    # Randomize picks for unlocked bowls that don't have picks yet
    for bowl in unlocked_bowls:
        if bowl.id not in current_picks:
            picked_team = random.choice(['favored', 'opponent'])
            new_pick = Pick(
                participant_id=participant.id,
                bowl_id=bowl.id,
                picked_team=picked_team
            )
            db.session.add(new_pick)

    # Update is_active
    participant.is_active = has_picks_in_any_unlocked_round(participant)

    db.session.commit()

    # Return the picks for the games on the picks page. Earlier games are not
    # on that page, so the page has no row to update for them.
    unlocked_bowl_ids = {bowl.id for bowl in unlocked_bowls}
    all_picks = {}
    for pick in Pick.query.filter_by(participant_id=participant.id).all():
        if pick.bowl_id in unlocked_bowl_ids:
            all_picks[pick.bowl_id] = pick.picked_team

    return jsonify({'success': True, 'picks': all_picks})


@app.route('/history')
def history():
    """Display history page with links to past results"""
    return render_template('history.html')


@app.route('/history/2025')
def history_2025():
    """Display 2025 bowl pool results"""
    return render_template('history_2025.html')


@app.route('/scoreboard')
def scoreboard():
    """Display scoreboard with all active participants' picks and scores"""
    participants = Participant.query.filter_by(is_active=True).all()
    bowls = Bowl.query.order_by(Bowl.datetime_utc).all()

    # Get round lock status - create a dict for easy lookup
    round_statuses = RoundStatus.query.all()
    round_locked = {rs.round_name: rs.is_locked for rs in round_statuses}

    # Get all picks
    all_picks = Pick.query.all()
    pick_dict = {}  # {(participant_id, bowl_id): pick}
    for pick in all_picks:
        pick_dict[(pick.participant_id, pick.bowl_id)] = pick

    # Calculate scores
    scores = calculate_scores()

    # Count picks per team for coloring (before games start)
    pick_counts = {}  # {bowl_id: {'favored': count, 'opponent': count}}
    for bowl in bowls:
        pick_counts[bowl.id] = {'favored': 0, 'opponent': 0}
        for participant in participants:
            pick = pick_dict.get((participant.id, bowl.id))
            if pick:
                pick_counts[bowl.id][pick.picked_team] += 1

    return render_template('scoreboard.html',
                           participants=participants,
                           bowls=bowls,
                           pick_dict=pick_dict,
                           scores=scores,
                           round_locked=round_locked,
                           pick_counts=pick_counts,
                           live=dict(score_updater.live),
                           total_participants=len(participants))


@app.route('/admin')
@admin_required
def admin_index():
    """Admin dashboard"""
    return render_template('admin_index.html')


@app.route('/admin/scores', methods=['GET', 'POST'])
@admin_required
def admin_scores():
    """Admin page to enter/update bowl scores"""
    if request.method == 'POST':
        bowl_id = request.form.get('bowl_id')
        bowl = Bowl.query.get(bowl_id)

        if bowl:
            bowl.favored_team_score = request.form.get('favored_team_score', type=int)
            bowl.opponent_score = request.form.get('opponent_score', type=int)
            bowl.status = request.form.get('status', 'not_started')
            bowl.is_ignored = request.form.get('is_ignored') == 'on'

            db.session.commit()
            flash(f'Updated {bowl.name}', 'success')

        return redirect(url_for('admin_scores'))

    bowls = Bowl.query.order_by(Bowl.datetime_utc).all()
    return render_template('admin_scores.html', bowls=bowls)


@app.route('/admin/update-scores', methods=['POST'])
@admin_required
def admin_update_scores():
    """Manually trigger score updates from ESPN API"""
    try:
        score_updater.update_scores()
        flash('Score update triggered successfully', 'success')
    except Exception as e:
        logger.error(f"Error triggering score update: {e}")
        flash(f'Error updating scores: {str(e)}', 'error')

    return redirect(url_for('admin_scores'))


@app.route('/admin/bowls', methods=['GET', 'POST'])
@admin_required
def admin_bowls():
    """Admin page to manage bowl games"""
    if request.method == 'POST':
        action = request.form.get('action')

        try:
            if action == 'add':
                # Validate inputs
                name = validate_string_length(request.form.get('name'), 'Bowl name', 100)
                favored_team = validate_string_length(request.form.get('favored_team'), 'Favored team', 100)
                opponent = validate_string_length(request.form.get('opponent'), 'Opponent', 100)
                tv_channel = validate_string_length(request.form.get('tv_channel'), 'TV channel', 50)

                if not name or not favored_team or not opponent:
                    flash('Bowl name, favored team, and opponent are required', 'error')
                    return redirect(url_for('admin_bowls'))

                try:
                    datetime_utc = datetime.fromisoformat(request.form.get('datetime_utc'))
                except (ValueError, TypeError):
                    flash('Invalid date/time format', 'error')
                    return redirect(url_for('admin_bowls'))

                # Add new bowl
                bowl = Bowl(
                    name=name,
                    datetime_utc=datetime_utc,
                    round=request.form.get('round', 'first_round'),
                    favored_team=favored_team,
                    opponent=opponent,
                    spread=float(request.form.get('spread')),
                    tv_channel=tv_channel
                )
                db.session.add(bowl)
                db.session.commit()
                flash(f'Added {bowl.name}', 'success')

            elif action == 'edit':
                bowl_id = request.form.get('bowl_id')
                bowl = Bowl.query.get(bowl_id)
                if bowl:
                    # Validate inputs
                    name = validate_string_length(request.form.get('name'), 'Bowl name', 100)
                    favored_team = validate_string_length(request.form.get('favored_team'), 'Favored team', 100)
                    opponent = validate_string_length(request.form.get('opponent'), 'Opponent', 100)
                    tv_channel = validate_string_length(request.form.get('tv_channel'), 'TV channel', 50)

                    if not name or not favored_team or not opponent:
                        flash('Bowl name, favored team, and opponent are required', 'error')
                        return redirect(url_for('admin_bowls'))

                    try:
                        datetime_utc = datetime.fromisoformat(request.form.get('datetime_utc'))
                    except (ValueError, TypeError):
                        flash('Invalid date/time format', 'error')
                        return redirect(url_for('admin_bowls'))

                    bowl.name = name
                    bowl.datetime_utc = datetime_utc
                    bowl.round = request.form.get('round', 'first_round')
                    bowl.favored_team = favored_team
                    bowl.opponent = opponent
                    bowl.spread = float(request.form.get('spread'))
                    bowl.tv_channel = tv_channel
                    db.session.commit()
                    flash(f'Updated {bowl.name}', 'success')

            elif action == 'delete':
                bowl_id = request.form.get('bowl_id')
                bowl = Bowl.query.get(bowl_id)
                if bowl:
                    db.session.delete(bowl)
                    db.session.commit()
                    flash(f'Deleted {bowl.name}', 'success')

        except ValueError as e:
            flash(str(e), 'error')
            return redirect(url_for('admin_bowls'))

        return redirect(url_for('admin_bowls'))

    bowls = Bowl.query.order_by(Bowl.datetime_utc).all()
    edit_bowl_id = request.args.get('edit', type=int)
    editing_bowl = None
    if edit_bowl_id:
        editing_bowl = Bowl.query.get(edit_bowl_id)

    return render_template('admin_bowls.html', bowls=bowls, editing_bowl=editing_bowl,
                           bowl_data_file=os.path.basename(app.config['BOWL_DATA_FILE']))


@app.route('/admin/bowls/import', methods=['POST'])
@admin_required
def admin_import_bowls():
    """Add or update every bowl game from the bowl data file"""
    path = app.config['BOWL_DATA_FILE']
    try:
        summary = import_bowls(path)
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error importing bowls from {path}: {e}")
        flash(f'Error updating bowl games: {e}', 'error')
        return redirect(url_for('admin_bowls'))

    flash(f"Bowl games updated from {os.path.basename(path)}: "
          f"{len(summary['added'])} added, {len(summary['updated'])} updated, "
          f"{len(summary['unchanged'])} unchanged, {len(summary['skipped'])} skipped", 'success')
    if summary['reordered']:
        flash('Team order changed (teams swapped, existing picks kept on the same team): '
              + ', '.join(summary['reordered']), 'success')
    if summary['skipped']:
        flash('Skipped because the game has started or its round is locked: '
              + ', '.join(summary['skipped']), 'error')
    return redirect(url_for('admin_bowls'))


@app.route('/admin/rounds', methods=['GET', 'POST'])
@admin_required
def admin_rounds():
    """Admin page to manage round lock status"""
    if request.method == 'POST':
        action = request.form.get('action')

        if action == 'toggle':
            round_name = request.form.get('round_name')
            round_status = RoundStatus.query.filter_by(round_name=round_name).first()
            if round_status:
                round_status.is_locked = not round_status.is_locked
                db.session.commit()
                status = "locked" if round_status.is_locked else "unlocked"
                flash(f'Round "{round_name}" is now {status}', 'success')

        elif action == 'sync':
            # Get all distinct rounds from bowls
            all_rounds = db.session.query(Bowl.round).distinct().all()
            all_round_names = [r[0] for r in all_rounds]

            # Get existing round status entries
            existing_statuses = RoundStatus.query.all()
            existing_names = {rs.round_name for rs in existing_statuses}

            # Create missing entries
            round_order = {
                'first_round': 1,
                'quarterfinals': 2,
                'semifinals': 3,
                'championship': 4
            }

            added = 0
            for round_name in all_round_names:
                if round_name not in existing_names:
                    order = round_order.get(round_name, 999)
                    new_status = RoundStatus(
                        round_name=round_name,
                        is_locked=False,
                        display_order=order
                    )
                    db.session.add(new_status)
                    added += 1

            db.session.commit()
            flash(f'Synced round status: added {added} new round(s)', 'success')

        return redirect(url_for('admin_rounds'))

    # Get all round statuses
    rounds = RoundStatus.query.order_by(RoundStatus.display_order).all()

    # Count games per round
    game_counts = {}
    for round_status in rounds:
        count = Bowl.query.filter_by(round=round_status.round_name).count()
        game_counts[round_status.round_name] = count

    # Check for rounds in bowls that don't have status entries
    all_rounds = db.session.query(Bowl.round).distinct().all()
    all_round_names = {r[0] for r in all_rounds}
    existing_status_names = {rs.round_name for rs in rounds}
    missing_rounds = all_round_names - existing_status_names

    return render_template('admin_rounds.html',
                           rounds=rounds,
                           game_counts=game_counts,
                           missing_rounds=missing_rounds)


@app.route('/admin/test-mode', methods=['GET', 'POST'])
@admin_required
def admin_test_mode():
    """Admin page to set test mode datetime override"""
    settings = Settings.get_instance()

    if request.method == 'POST':
        action = request.form.get('action')

        if action == 'set':
            datetime_str = request.form.get('override_datetime')
            try:
                override_dt = datetime.fromisoformat(datetime_str)
                settings.override_datetime = override_dt
                db.session.commit()
                flash(f'Test mode enabled: Time set to {override_dt.strftime("%Y-%m-%d %H:%M UTC")}', 'success')
            except ValueError:
                flash('Invalid datetime format', 'error')

        elif action == 'clear':
            settings.override_datetime = None
            db.session.commit()
            flash('Test mode disabled: Using real time', 'success')

        return redirect(url_for('admin_test_mode'))

    # Get first bowl game for reference
    first_bowl = Bowl.query.order_by(Bowl.datetime_utc).first()
    if first_bowl:
        t_before = first_bowl.datetime_utc + timedelta(hours=-1)
        t_after = first_bowl.datetime_utc + timedelta(hours=1)
    else:
        t_before = None
        t_after = None
    
    return render_template('admin_test_mode.html',
                           settings=settings,
                           current_datetime=get_current_datetime(),
                           real_datetime=datetime.now(timezone.utc).replace(tzinfo=None),
                           first_bowl=first_bowl,
                           t_before=t_before,
                           t_after=t_after,
                           )


@app.route('/admin/skin', methods=['GET', 'POST'])
@admin_required
def admin_skin():
    """Admin page to choose the skin everyone sees, or rotate skins daily"""
    available = skins.available_skins()

    if request.method == 'POST':
        fixed = request.form.get('skin', skins.DEFAULT)
        if fixed != skins.DEFAULT and not skins.is_skin(fixed):
            flash('Unknown skin', 'error')
            return redirect(url_for('admin_skin'))
        rotation = []
        if request.form.get('mode') == 'rotate':
            rotation = skins.parse_rotation(','.join(request.form.getlist('rotation')))
            if len(rotation) < 2:
                flash('Pick at least two looks to rotate through', 'error')
                return redirect(url_for('admin_skin'))
        SiteOption.set('skin', '' if fixed == skins.DEFAULT else fixed)
        SiteOption.set('skin_rotation', ','.join(rotation))
        db.session.commit()
        flash('Skin settings saved', 'success')
        return redirect(url_for('admin_skin'))

    fixed = SiteOption.get('skin') or skins.DEFAULT
    rotation_text = SiteOption.get('skin_rotation')
    rotation = skins.parse_rotation(rotation_text)
    titles = {s['name']: s['title'] for s in available}
    today = skins.pool_today()
    schedule = []
    for offset in range(7):
        day = today + timedelta(days=offset)
        name = skins.skin_for_day(fixed, rotation_text, day)
        schedule.append((day, titles.get(name, 'Standard')))
    return render_template('admin_skin.html', available=available, fixed=fixed,
                           rotation=rotation, schedule=schedule, default_name=skins.DEFAULT)


@app.route('/admin/participants', methods=['GET', 'POST'])
@admin_required
def admin_participants():
    """Admin page to manage participants"""
    if request.method == 'POST':
        action = request.form.get('action')

        try:
            if action == 'add':
                # Validate inputs
                name = validate_string_length(request.form.get('name'), 'Name', 100)
                if not name:
                    flash('Name is required', 'error')
                    return redirect(url_for('admin_participants'))

                nickname = validate_string_length(request.form.get('nickname'), 'Nickname', 50)
                email = validate_and_sanitize_email(request.form.get('email'))

                # Add new participant
                participant = Participant(
                    name=sanitize_name(name),
                    nickname=sanitize_name(nickname) if nickname else None,
                    email=email,
                    invite_token=Participant.generate_token(),
                    is_admin=request.form.get('is_admin') == 'on'
                )
                db.session.add(participant)
                db.session.commit()
                flash(f'Added {participant.name}', 'success')

            elif action == 'edit':
                participant_id = request.form.get('participant_id')
                participant = Participant.query.get(participant_id)
                if participant:
                    # Validate inputs
                    name = validate_string_length(request.form.get('name'), 'Name', 100)
                    if not name:
                        flash('Name is required', 'error')
                        return redirect(url_for('admin_participants'))

                    nickname = validate_string_length(request.form.get('nickname'), 'Nickname', 50)
                    email = validate_and_sanitize_email(request.form.get('email'))

                    participant.name = sanitize_name(name)
                    participant.nickname = sanitize_name(nickname) if nickname else None
                    participant.email = email
                    participant.is_admin = request.form.get('is_admin') == 'on'
                    db.session.commit()
                    flash(f'Updated {participant.name}', 'success')

            elif action == 'delete':
                participant_id = request.form.get('participant_id')
                participant = Participant.query.get(participant_id)
                if participant:
                    db.session.delete(participant)
                    db.session.commit()
                    flash(f'Deleted {participant.name}', 'success')

        except ValueError as e:
            flash(str(e), 'error')
            return redirect(url_for('admin_participants'))

        return redirect(url_for('admin_participants'))

    participants = Participant.query.all()
    edit_participant_id = request.args.get('edit', type=int)
    editing_participant = None
    if edit_participant_id:
        editing_participant = Participant.query.get(edit_participant_id)

    return render_template('admin_participants.html', participants=participants, editing_participant=editing_participant)


def send_participant_email(participant, base_url, subject, body_template):
    """Send email to a single participant using Mailgun API

    Args:
        participant: Participant object
        base_url: Base URL for the application
        subject: Email subject line
        body_template: Email body as a Jinja2 template string.
                      Supports {{ login_url }} and {{ display_name }} variables.
    """
    api_key = os.environ.get('MAILGUN_API_KEY')
    if not api_key:
        raise ValueError('MAILGUN_API_KEY environment variable not set')

    mailgun_domain = os.environ.get('MAILGUN_DOMAIN')
    if not mailgun_domain:
        raise ValueError('MAILGUN_DOMAIN environment variable not set')

    email_from = os.environ.get('EMAIL_FROM')
    if not email_from:
        raise ValueError('EMAIL_FROM environment variable not set')

    # Sanitize names to prevent email header injection
    display_name = sanitize_name(participant.get_display_name())
    participant_name = sanitize_name(participant.name)

    login_url = f"{base_url}/login?token={participant.invite_token}"

    # Render body template with Jinja2
    template = Template(body_template)
    email_body = template.render(
        login_url=login_url,
        display_name=display_name
    )

    data = {
        "from": email_from,
        "to": f"{participant_name} <{participant.email}>",
        "subject": subject,
        "text": email_body
    }

    # Optional: direct replies to a real mailbox instead of the sending domain
    reply_to = os.environ.get('REPLY_TO')
    if reply_to:
        data["h:Reply-To"] = reply_to

    response = requests.post(
        f"https://api.mailgun.net/v3/{mailgun_domain}/messages",
        auth=("api", api_key),
        data=data
    )

    return response


@app.route('/admin/email-participants', methods=['GET', 'POST'])
@admin_required
def admin_email_participants():
    """Admin page to email participants with customizable messages"""
    # Default email template
    default_subject = "Bowl Pool - Your Login Link"
    default_body = """Hello {{ display_name }},

Welcome to the Bowl Pool! You can access your account and make your picks using the following link:

{{ login_url }}

Good luck!

Bowl Pool Admin"""

    if request.method == 'POST':
        # Get base URL from request
        base_url = request.url_root.rstrip('/')

        # Get form data
        subject = request.form.get('subject', '').strip()
        body = request.form.get('body', '').strip()
        is_active_filter = request.form.get('is_active_filter', 'all')

        if not subject:
            flash('Subject is required', 'error')
            return redirect(url_for('admin_email_participants'))

        if not body:
            flash('Body is required', 'error')
            return redirect(url_for('admin_email_participants'))

        # Filter participants based on is_active_filter
        if is_active_filter == 'active':
            participants = Participant.query.filter_by(is_active=True).all()
        elif is_active_filter == 'not_active':
            participants = Participant.query.filter_by(is_active=False).all()
        elif is_active_filter == 'admin':
            participants = Participant.query.filter_by(is_admin=True).all()
        else:  # 'all'
            participants = Participant.query.all()

        success_count = 0
        error_count = 0
        errors = []

        for participant in participants:
            if not participant.email:
                errors.append(f"{participant.name}: No email address")
                error_count += 1
                continue

            try:
                response = send_participant_email(participant, base_url, subject, body)
                if response.status_code == 200:
                    success_count += 1
                else:
                    errors.append(f"{participant.name}: {response.status_code} - {response.text}")
                    error_count += 1
            except Exception as e:
                errors.append(f"{participant.name}: {str(e)}")
                error_count += 1

        if success_count > 0:
            flash(f'Successfully sent {success_count} email(s)', 'success')
        if error_count > 0:
            flash(f'Failed to send {error_count} email(s)', 'error')
            for error in errors:
                flash(error, 'error')

        return redirect(url_for('admin_email_participants'))

    # GET request - show the page with prepopulated values
    all_participants = Participant.query.all()
    participants_with_email = [p for p in all_participants if p.email]
    participants_without_email = [p for p in all_participants if not p.email]

    return render_template('admin_email_participants.html',
                           participants_with_email=participants_with_email,
                           participants_without_email=participants_without_email,
                           default_subject=default_subject,
                           default_body=default_body)


@app.route('/admin/backup')
@admin_required
def admin_backup():
    """Admin page to download database backup"""
    return render_template('admin_backup.html', current_datetime=get_current_datetime())


@app.route('/admin/backup/download')
@admin_required
def admin_backup_download():
    """Download database backup"""
    try:
        db_uri = app.config['SQLALCHEMY_DATABASE_URI']
        timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')

        # Handle SQLite databases
        if db_uri.startswith('sqlite:///'):
            # Get the database file path
            db_path = db_uri.replace('sqlite:///', '')
            if not os.path.isabs(db_path):
                # Relative path - resolve it
                db_path = os.path.join(os.getcwd(), db_path)

            if not os.path.exists(db_path):
                flash('Database file not found', 'error')
                return redirect(url_for('admin_backup'))

            # Create SQL dump using sqlite3 command
            try:
                result = subprocess.run(
                    ['sqlite3', db_path, '.dump'],
                    capture_output=True,
                    text=True,
                    timeout=30
                )
                if result.returncode != 0:
                    raise Exception(f"sqlite3 dump failed: {result.stderr}")

                sql_dump = result.stdout
                filename = f'bowl_pool_backup_{timestamp}.sql'

                return Response(
                    sql_dump,
                    mimetype='application/sql',
                    headers={'Content-Disposition': f'attachment; filename={filename}'}
                )
            except FileNotFoundError:
                # sqlite3 command not found, fall back to copying the raw database file
                filename = f'bowl_pool_backup_{timestamp}.db'
                return send_file(
                    db_path,
                    as_attachment=True,
                    download_name=filename,
                    mimetype='application/x-sqlite3'
                )

        # Handle PostgreSQL databases
        elif db_uri.startswith('postgresql://'):
            # Create temporary file for dump
            temp_dir = tempfile.mkdtemp()
            try:
                dump_file = os.path.join(temp_dir, f'bowl_pool_backup_{timestamp}.sql')

                # Use pg_dump command
                result = subprocess.run(
                    ['pg_dump', db_uri, '-f', dump_file],
                    capture_output=True,
                    text=True,
                    timeout=60
                )

                if result.returncode != 0:
                    raise Exception(f"pg_dump failed: {result.stderr}")

                if not os.path.exists(dump_file):
                    raise Exception("Dump file was not created")

                # Read the dump file and return it
                with open(dump_file, 'r') as f:
                    sql_dump = f.read()

                filename = f'bowl_pool_backup_{timestamp}.sql'

                return Response(
                    sql_dump,
                    mimetype='application/sql',
                    headers={'Content-Disposition': f'attachment; filename={filename}'}
                )
            finally:
                # Clean up temporary directory
                shutil.rmtree(temp_dir, ignore_errors=True)

        else:
            flash('Unsupported database type for backup', 'error')
            return redirect(url_for('admin_backup'))

    except subprocess.TimeoutExpired:
        flash('Database backup timed out', 'error')
        return redirect(url_for('admin_backup'))
    except Exception as e:
        flash(f'Error creating backup: {str(e)}', 'error')
        return redirect(url_for('admin_backup'))


# =============================================================================
# Deployment (see DEPLOYMENT.md)
# =============================================================================

# Set by deploy/bowl_pool-start.sh on edge; lets the GitHub Action confirm
# which commit is actually serving after a restart.
GIT_SHA = os.environ.get('GIT_SHA', 'unknown')


@app.route('/live/<int:bowl_id>.json')
def live_game(bowl_id):
    """What is happening right now in one game, for the scoreboard's field view."""
    bowl = Bowl.query.get_or_404(bowl_id)
    details = score_updater.live.get(bowl.id) if bowl.status == 'in_progress' else None
    response = jsonify({
        'name': bowl.name,
        'status': bowl.status,
        'favored': {'name': bowl.favored_team, 'score': bowl.favored_team_score},
        'opponent': {'name': bowl.opponent, 'score': bowl.opponent_score},
        'clock': details['clock'] if details else '',
        'down': details['down'] if details else '',
        'red_zone': bool(details and details['red_zone']),
        'field': details.get('field') if details else None,
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/healthz')
def healthz():
    """Liveness check that also reports the running commit."""
    return jsonify({'status': 'ok', 'git_sha': GIT_SHA})


@app.route('/webhook/update', methods=['POST'])
@csrf.exempt
def webhook_update():
    """Trigger a redeploy by shutting the server down.

    On edge, systemd restarts bowl_pool.service and the start script pulls
    origin/main before relaunching gunicorn, so "restart" is "deploy".
    Requires "Authorization: Bearer <DEPLOY_TOKEN>". When DEPLOY_TOKEN is
    unset (local dev) the route does not exist. CSRF is exempted because
    the caller is GitHub Actions, not a browser session.
    """
    token = os.environ.get('DEPLOY_TOKEN')
    if not token:
        return jsonify({'error': 'not found'}), 404
    scheme, _, presented = request.headers.get('Authorization', '').partition(' ')
    if scheme.lower() != 'bearer' or not hmac.compare_digest(presented.strip(), token):
        return jsonify({'error': 'unauthorized'}), 401

    def shutdown():
        # A gunicorn worker's parent is the gunicorn master. SIGTERM asks it
        # to shut down gracefully once in-flight requests complete, and it
        # exits 0, which is why the unit uses Restart=always.
        os.kill(os.getppid(), signal.SIGTERM)

    logger.warning('Deploy webhook accepted at %s; shutting down for restart', GIT_SHA)
    threading.Timer(1.0, shutdown).start()
    return jsonify({'status': 'restarting', 'git_sha': GIT_SHA}), 202


if __name__ == '__main__':
    app.run(debug=True)
