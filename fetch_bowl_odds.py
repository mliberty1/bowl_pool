"""
Fetch the postseason schedule and current spreads from ESPN and write them to
a JSON file that the admin "Update All Bowl Games" button imports.

The spreads are ESPN's current lines (DraftKings), the same numbers shown at
https://www.espn.com/college-football/odds -- not the opening lines.

Games whose teams are not yet known (TBD) or that have no line are skipped.

Usage:
    python fetch_bowl_odds.py                 # season 2026, games from Dec 18
    python fetch_bowl_odds.py --season 2027 --start 2027-12-17
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

import requests

ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard"

# December is always standard time on the US east coast.
EASTERN = timezone(timedelta(hours=-5))

CFP_ROUNDS = [
    ('First Round', 'first_round', 'CFP First Round'),
    ('Quarterfinal', 'quarterfinals', None),
    ('Semifinal', 'semifinals', None),
    ('National Championship', 'championship', None),
]


def classify(headline):
    """Return (round, cfp_prefix) for an ESPN game note headline."""
    if headline and headline.startswith('College Football Playoff'):
        for marker, round_name, prefix in CFP_ROUNDS:
            if marker in headline:
                return round_name, prefix
    return 'first_round', None


def bowl_name(headline, prefix, away, home, neutral):
    if prefix:
        sep = 'vs' if neutral else 'at'
        return f'{prefix}: {away} {sep} {home}'
    if headline and headline.startswith('College Football Playoff'):
        # e.g. "College Football Playoff Quarterfinal at the Rose Bowl Presented by Prudential"
        return headline.replace('College Football Playoff', 'CFP', 1)
    return headline


def parse_event(event):
    comp = event['competitions'][0]
    headline = (comp.get('notes') or [{}])[0].get('headline')
    teams = {c['homeAway']: c['team'] for c in comp['competitors']}
    home, away = teams['home'], teams['away']
    if home.get('location', 'TBD') == 'TBD' or away.get('location', 'TBD') == 'TBD':
        return None, 'teams TBD'

    odds = next((o for o in comp.get('odds', []) if o.get('spread') is not None), None)
    if odds is None:
        return None, 'no line'

    # Keep ESPN's team order: away team first (left), home team second (right).
    # The app's "favored_team"/"opponent" columns are really the left/right
    # teams, and the spread is the left team's line (negative = left team
    # favored, positive = right team favored).
    # ESPN's "spread" is the home team's line, so the away line is its negation.
    home_name, away_name = home['location'], away['location']
    spread = -float(odds['spread']) + 0.0  # + 0.0 turns -0.0 into 0.0

    round_name, prefix = classify(headline)
    tv = ', '.join(n for b in comp.get('broadcasts', []) for n in b.get('names', []))
    kickoff = datetime.strptime(event['date'], '%Y-%m-%dT%H:%MZ')

    return {
        'espn_id': event['id'],
        'name': bowl_name(headline, prefix, away_name, home_name, comp.get('neutralSite')),
        'datetime_utc': kickoff.strftime('%Y-%m-%dT%H:%M'),
        'round': round_name,
        'favored_team': away_name,
        'opponent': home_name,
        'spread': spread,
        'over_under': odds.get('overUnder'),
        'tv_channel': tv or None,
        'line_source': (odds.get('provider') or {}).get('name'),
        'espn_line': odds.get('details'),
    }, None


def fetch(season):
    url = f"{ESPN_SCOREBOARD}?dates={season}&seasontype=3&groups=80&limit=300"
    response = requests.get(url, timeout=20)
    response.raise_for_status()
    return response.json().get('events', [])


def main():
    sys.stdout.reconfigure(errors='replace')  # Windows consoles can't print e.g. "Hawaiʻi"
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--season', type=int, default=2026)
    parser.add_argument('--start', default=None, help='First game date (Eastern), YYYY-MM-DD. Default: Dec 18 of the season.')
    parser.add_argument('--output', default=None, help='Default: data/bowls_<season>.json')
    args = parser.parse_args()

    start_local = datetime.strptime(args.start or f'{args.season}-12-18', '%Y-%m-%d').replace(tzinfo=EASTERN)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    output = args.output or f'data/bowls_{args.season}.json'

    bowls = []
    for event in fetch(args.season):
        kickoff = datetime.strptime(event['date'], '%Y-%m-%dT%H:%MZ')
        if kickoff < start_utc:
            continue
        bowl, skip_reason = parse_event(event)
        if bowl is None:
            print(f"skip  {event['date']}  {event.get('name')}  ({skip_reason})")
            continue
        bowls.append(bowl)

    bowls.sort(key=lambda b: b['datetime_utc'])
    data = {
        'season': args.season,
        'source': 'ESPN (current DraftKings lines, as shown on espn.com/college-football/odds)',
        'fetched_at_utc': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'spread_convention': 'favored_team is the away (left) team and opponent the home (right) team, as ESPN lists them; spread is applied to favored_team (negative = away team favored, positive = home team favored)',
        'bowls': bowls,
    }
    with open(output, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write('\n')

    for b in bowls:
        print(f"{b['datetime_utc']}  {b['name']:<45}  {b['favored_team']} ({b['spread']:+g}) at {b['opponent']}   [{b['espn_line']}]")
    print(f"\nWrote {len(bowls)} games to {output}")


if __name__ == '__main__':
    main()
