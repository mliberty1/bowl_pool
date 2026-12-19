"""Skins: optional looks layered on top of the standard theme.

A skin is a stylesheet in static/skins/<name>.css that overrides some of the
values in static/theme.css, plus optional replacement page templates in
templates/skins/<name>/. See CUSTOMIZING.md.
"""
import os
import re
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    POOL_TZ = ZoneInfo('America/New_York')
except Exception:  # no time zone database (e.g. Windows without tzdata)
    POOL_TZ = timezone(timedelta(hours=-5))

SKIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'skins')
DEFAULT = 'default'   # the standard look: no skin stylesheet at all
_NAME = re.compile(r'^[a-z0-9][a-z0-9-]{0,39}$')


def available_skins():
    """Skins found on disk as [{'name', 'title'}], in name order.

    The title is the text of the stylesheet's first comment, up to a colon.
    """
    skins = []
    if not os.path.isdir(SKIN_DIR):
        return skins
    for filename in sorted(os.listdir(SKIN_DIR)):
        name, ext = os.path.splitext(filename)
        if ext != '.css' or not _NAME.match(name) or name == DEFAULT:
            continue
        title = name.replace('-', ' ').title()
        try:
            with open(os.path.join(SKIN_DIR, filename), encoding='utf-8') as f:
                match = re.match(r'\s*/\*\s*(.+?)\s*(?::|\*/)', f.read(300), re.S)
            if match:
                title = match.group(1).strip()
        except OSError:
            pass
        skins.append({'name': name, 'title': title})
    return skins


def is_skin(name):
    return bool(name) and any(s['name'] == name for s in available_skins())


def pool_today():
    """Today's date where the pool is played (US Eastern)."""
    return datetime.now(POOL_TZ).date()


def parse_rotation(text):
    """'daylight,default,holiday' -> the names that still exist, in order."""
    names = [n.strip() for n in (text or '').split(',') if n.strip()]
    return [n for n in names if n == DEFAULT or is_skin(n)]


def skin_for_day(fixed, rotation, day=None):
    """The skin everyone sees on a given day, or None for the standard look.

    With a rotation, each day takes the next skin in the list; otherwise the
    fixed skin applies. A skin whose file has gone is treated as the default.
    """
    names = parse_rotation(rotation)
    if names:
        name = names[(day or pool_today()).toordinal() % len(names)]
    else:
        name = fixed
    return name if is_skin(name) else None
