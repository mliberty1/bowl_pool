# Development Guide

## Setup

### Prerequisites
- Python 3.13+
- PostgreSQL (for production) or SQLite (for local development)

### Local Development Setup

1. Clone the repository:
```bash
git clone <your-repo-url>
cd bowl_pool
```

2. Create a virtual environment:
```bash
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
```

3. Install dependencies:
```bash
pip install -r requirements.txt
```

4. Set up environment variables:
```bash
cp .env.example .env
# Edit .env with your settings (use SQLite for local dev)
```

5. Initialize the database:
```bash
python init_db.py
```

6. (Optional) Seed with sample data:
```bash
python seed_data.py
```

7. Run the application:
```bash
python app.py
```

The application will be available at http://localhost:5000

## Database

### SQLite (Development)
The default configuration uses SQLite, which requires no setup. The database file `bowl_pool.db` will be created automatically.

### PostgreSQL (Production)
Set the `DATABASE_URL` environment variable:
```
DATABASE_URL=postgresql://username:password@localhost/bowl_pool
```

## Usage

### Admin Access
After seeding the database, use the admin user's invite token to log in. The token will be printed in the console when running `seed_data.py`.

### Adding Participants
1. Log in as an admin
2. Navigate to "Admin: Manage Participants"
3. Add participants and copy their unique invite tokens
4. Share the tokens with participants for login

### Adding Bowl Games
1. Log in as an admin
2. Navigate to "Admin: Manage Bowls"
3. Add bowl games with teams, spreads, and dates

### Entering Scores
1. Log in as an admin
2. Navigate to "Admin: Enter Scores"
3. Update scores and game status as games complete

## Deployment

Production runs on the home `edge` server behind Caddy. Every push to
`main` deploys automatically; see [DEPLOYMENT.md](DEPLOYMENT.md) for how
that works and how to recover from a bad push.

`render.yaml` is the older Render.com configuration, kept until the Render
service is deleted. On Render the one-time setup was `python init_db.py`
then `python seed_data.py` in the Render shell.

## Features

- **Authentication**: Token-based login (no passwords needed)
- **Pick Entry**: Participants select winners against the spread
- **Pick Locking**: Picks lock when the first game starts
- **Scoreboard**: Dynamic table showing all picks and scores
- **Scoring**: Winners get +1 per loser, losers get -1 per winner
- **Admin Controls**: Manage bowls, participants, and scores

## File Structure

```
bowl_pool/
├── app.py                 # Main Flask application
├── models.py              # Database models
├── config.py              # Configuration
├── init_db.py             # Database initialization
├── seed_data.py           # Sample data seeding
├── requirements.txt       # Python dependencies
├── render.yaml            # Legacy Render deployment config
├── deploy/                # edge start script and systemd unit
├── DEPLOYMENT.md          # How production deploys work
├── templates/             # HTML templates
│   ├── base.html
│   ├── login.html
│   ├── picks.html
│   ├── scoreboard.html
│   ├── admin_scores.html
│   ├── admin_bowls.html
│   └── admin_participants.html
└── .env                   # Environment variables (not in git)
```

## Loading a season's bowl games

`fetch_bowl_odds.py` pulls the postseason schedule and current spreads
(DraftKings lines, the same ones shown on espn.com/college-football/odds)
from ESPN and writes `data/bowls_<season>.json`. Games with TBD teams or no
line are skipped. Teams keep ESPN's order: the away team is first (left,
`favored_team`) and the home team second (right, `opponent`). The spread is
the away team's line, so it is positive when the home team is favored.

```bash
python fetch_bowl_odds.py                  # season 2026, games from Dec 18 (Eastern)
python fetch_bowl_odds.py --season 2027 --start 2027-12-17
```

Commit the file, deploy, then press **Update All Bowl Games** on
`/admin/bowls`. It adds new games and updates existing ones (matched by their
two teams, or else by bowl name). It skips games that have started or whose
round is locked. If a bowl's teams are stored in the other order, they are
put in the file's order and existing picks are flipped, so everyone keeps the
team they chose. Point the button at
a different file with the `BOWL_DATA_FILE` environment variable.
