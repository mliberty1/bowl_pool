"""
Near-real-time bowl scores from ESPN's Fastcast WebSocket.

This is the feed espn.com itself uses to update its scoreboard pages. It is
undocumented and unsupported, so the listener is written to fail safe: any
surprise (bad message, patch that does not apply, silence, disconnect) drops
the connection and starts over from a fresh snapshot, and the periodic REST
poll in score_updater.py keeps running as a safety net.

Protocol, as observed:
  1. GET HOST_URL returns the WebSocket host, port and a token.
  2. Send {"op": "C"}; the reply carries a session id (sid).
  3. Send {"op": "S", "sid": ..., "tc": TOPIC} to subscribe.
  4. The server answers with op "H" whose "pl" is the URL of a checkpoint: a
     full JSON snapshot of every game in the topic.
  5. Then come op "R" (patches made since the checkpoint) and op "P" (live)
     messages. Each holds a zlib-compressed, base64-encoded list of JSON-patch
     style operations whose paths start with the game's uid, e.g.
     "s:20~l:23~e:401874406~c:401874406/competitors/0/score".
  6. {"op": "B"} arrives every 10 seconds as a heartbeat.
"""

import base64
import copy
import json
import logging
import threading
import time
import zlib

import requests
from websockets.sync.client import connect

logger = logging.getLogger(__name__)


class FastcastListener:
    HOST_URL = "https://fastcast.semfs.engsvc.go.com/public/websockethost"
    TOPIC = "event-football-college-football"
    SILENCE_TIMEOUT = 60    # heartbeats come every 10 s; reconnect after this long without one
    RECONNECT_MIN = 5
    RECONNECT_MAX = 300

    def __init__(self, on_games):
        """on_games(games) is called from the listener thread with games in
        the shape of the REST scoreboard's events, whenever a score, status,
        clock, down or possession changes (and once for every game after each (re)connect)."""
        self.on_games = on_games
        self.events = {}        # uid -> full event dict from the feed
        self.signatures = {}    # uid -> last (status, scores, situation) passed to on_games
        self.connected = False
        self._thread = None

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="fastcast", daemon=True)
            self._thread.start()

    def _run(self):
        delay = self.RECONNECT_MIN
        while True:
            started = time.monotonic()
            try:
                self._session()
            except Exception as e:
                logger.warning(f"Fastcast connection ended: {type(e).__name__}: {e}")
            self.connected = False
            # Back off while it keeps failing; start over after a good run.
            if time.monotonic() - started > 600:
                delay = self.RECONNECT_MIN
            time.sleep(delay)
            delay = min(delay * 2, self.RECONNECT_MAX)

    def _session(self):
        host = requests.get(self.HOST_URL, timeout=10).json()
        uri = (f"wss://{host['ip']}:{host['securePort']}/FastcastService/pubsub/profiles/12000"
               f"?TrafficManager-Token={host['token']}")
        with connect(uri, max_size=None, open_timeout=20, origin="https://www.espn.com") as ws:
            ws.send(json.dumps({"op": "C"}))
            have_snapshot = False
            while True:
                msg = json.loads(ws.recv(timeout=self.SILENCE_TIMEOUT))
                op = msg.get("op")
                if op == "C":
                    ws.send(json.dumps({"op": "S", "sid": msg["sid"], "tc": self.TOPIC}))
                elif op == "H":
                    self._load_snapshot(msg["pl"])
                    have_snapshot = True
                    self.connected = True
                    logger.info(f"Fastcast connected: tracking {len(self.events)} games")
                    self._publish(self.events.keys())
                elif op in ("P", "R") and have_snapshot:
                    self._publish(self._apply_patches(self._decode(msg["pl"])))

    def _load_snapshot(self, payload):
        if isinstance(payload, str) and payload.startswith("http"):
            data = requests.get(payload, timeout=20).json()
        else:
            data = self._decode(payload)
        self.events = {
            event["uid"]: event
            for sport in data.get("sports", [])
            for league in sport.get("leagues", [])
            for event in league.get("events", [])
        }
        # Report every game again: scores may have changed while disconnected.
        self.signatures = {}

    @staticmethod
    def _decode(payload):
        """Unwrap a message payload: JSON, optionally zlib + base64 inside."""
        data = json.loads(payload) if isinstance(payload, str) else payload
        if isinstance(data, dict) and "pl" in data:
            inner = data["pl"]
            if data.get("~c"):
                inner = zlib.decompress(base64.b64decode(inner)).decode("utf-8")
            data = json.loads(inner) if isinstance(inner, str) else inner
        return data

    def _apply_patches(self, operations):
        """Apply JSON Patch (RFC 6902) operations; return the uids they touched.

        Raises on anything that does not apply cleanly, which ends the session
        and so reloads a fresh snapshot.
        """
        touched = set()
        for operation in operations:
            kind = operation["op"]
            if kind == "test":
                continue
            uid = operation["path"].split("/", 1)[0]
            if kind in ("copy", "move"):
                value = copy.deepcopy(self._get(operation["from"]))
                if kind == "move":
                    self._remove(operation["from"])
                    touched.add(operation["from"].split("/", 1)[0])
                self._set(operation["path"], value, insert=True)
            elif kind == "remove":
                self._remove(operation["path"])
            elif kind in ("add", "replace"):
                self._set(operation["path"], operation["value"], insert=(kind == "add"))
            else:
                raise ValueError(f"unknown patch operation {kind!r}")
            touched.add(uid)
        return touched

    def _parent(self, path):
        """Return (container, last key) for a path, or (None, None) when the
        path is in a game we were never given."""
        uid, *keys = path.split("/")
        if not keys:
            return self.events, uid
        if uid not in self.events:
            return None, None
        target = self.events[uid]
        for key in keys[:-1]:
            target = target[int(key)] if isinstance(target, list) else target[key]
        return target, keys[-1]

    def _get(self, path):
        target, key = self._parent(path)
        return target[int(key)] if isinstance(target, list) else target[key]

    def _set(self, path, value, insert):
        target, key = self._parent(path)
        if target is None:
            return
        if isinstance(target, list):
            if insert:
                target.insert(len(target) if key == "-" else int(key), value)
            else:
                target[int(key)] = value
        else:
            target[key] = value

    def _remove(self, path):
        target, key = self._parent(path)
        if target is None:
            return
        if isinstance(target, list):
            del target[int(key)]
        else:
            target.pop(key, None)
        if target is self.events:
            self.signatures.pop(key, None)

    def _publish(self, uids):
        """Pass on the games among uids whose score, status or situation changed."""
        games = []
        for uid in list(uids):
            event = self.events.get(uid)
            if not isinstance(event, dict):
                continue
            try:
                game = self._as_scoreboard_game(event)
            except (KeyError, TypeError, AttributeError):
                continue    # not a normal two-team game (yet)
            status = game["competitions"][0]["status"]["type"]
            competition = game["competitions"][0]
            situation = competition.get("situation") or {}
            signature = (
                status.get("name"), status.get("state"), status.get("completed"),
                tuple(c.get("score") for c in competition["competitors"]),
                # what the scoreboard shows for a game in progress
                competition["status"].get("displayClock"), competition["status"].get("period"),
                situation.get("downDistanceText"), situation.get("possession"),
                # what the field view shows on top of that
                situation.get("yardLine"), (situation.get("lastPlay") or {}).get("id"),
                situation.get("homeTimeouts"), situation.get("awayTimeouts"),
            )
            if self.signatures.get(uid) != signature:
                self.signatures[uid] = signature
                games.append(game)
        if games:
            self.on_games(games)

    @staticmethod
    def _as_scoreboard_game(event):
        """Reshape a Fastcast event into the REST scoreboard's event shape."""
        return {
            "id": event.get("id"),
            "competitions": [{
                "competitors": [
                    {"id": c.get("id"),
                     "homeAway": c.get("homeAway"),
                     "team": {"displayName": c["displayName"], "location": c.get("location"),
                              "abbreviation": c.get("abbreviation"), "color": c.get("color")},
                     "score": c.get("score")}
                    for c in event["competitors"]
                ],
                "status": {
                    "type": dict(event["fullStatus"]["type"]),
                    "displayClock": event["fullStatus"].get("displayClock"),
                    "period": event["fullStatus"].get("period"),
                },
                "situation": event.get("situation"),
            }],
        }
