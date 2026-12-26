"""Relay server for the online race of MyHome SnakeLock.

It pairs two players (random queue or a 4-digit friend room code) and passes progress messages between them.
The game itself runs on the phones; the server only checks that nobody reports impossible progress.
  pip install websockets
  python relay_server.py            (listens on $PORT, default 8765)
Put it behind TLS (Render, Railway, Fly.io, Caddy, nginx ...) and use the wss:// address as MP_URL in main.gd.
"""
import asyncio
import bisect
import hashlib
import json
import os
import random
import re
import time

DIFFICULTIES = 3               # easy / normal / hard race boards (the phones know which level each one is)
MIN_SECONDS_PER_SNAKE = 0.10   # nobody can clear snakes faster than this (anti-cheat)

# ---- friends + top list ("social"): everything lives in memory. The phones send their own progress again every
# time they open the game, so a restart of a free server (they sleep) heals by itself and needs no database.
CODE_RE = re.compile(r"^[0-9]{8}$")
MAX_PROFILES = 100000
MAX_FRIENDS = 100
BOARD_SIZE = 20
BOARD_REFRESH_S = 20.0
PROFILE_TTL_S = 90 * 24 * 3600.0
MAX_LEVEL = 100000
FIRST_UPLOAD_CAP = 3000          # the highest level a brand-new code may start with
SECONDS_PER_LEVEL = 5.0          # after that at most one more level per 5 seconds since the last upload


BAD_WORDS = ("fuck", "shit", "bitch", "cunt", "nigg", "faggot", "whore", "傻逼", "操你", "他妈的", "妈的", "去死", "狗日")


def clean_nick(v):
    s = "".join(ch for ch in str(v)[:40] if ch.isalnum() or ch in " -_#")
    s = s.strip()[:16]
    low = s.lower().replace(" ", "").replace("_", "").replace("-", "")
    if not s or any(w in low for w in BAD_WORDS):      # a short list only: it cannot catch everything
        return "Snake"
    return s


class Player:
    def __init__(self, send):
        self.send = send          # async function: send(dict)
        self.opp = None
        self.room = None          # shared dict {"over": bool}
        self.ready = False
        self.rematch = False
        self.h = 0
        self.total = 0
        self.n = 0
        self.t0 = 0.0             # when the race started
        self.diff = 0             # race difficulty this player asked for
        self.last_emote = -1e9
        self.last_social = -1e9   # rate limit of the social messages


class Hub:
    def __init__(self):
        self.waiting = {}         # difficulty -> the random-queue player
        self.rooms = {}           # friend code -> waiting player
        self.profiles = {}        # 8-digit friend code -> {"h": hash of the secret, "nick", "max", "ts"}
        self.board_t = -1e9
        self.board = []           # top list, cached
        self.asc = []             # all levels, ascending, cached (for the rank)

    def now(self):
        return time.monotonic()

    def wall(self):
        return time.time()

    def refresh_board(self):
        t = self.wall()
        if t - self.board_t < BOARD_REFRESH_S:
            return
        self.board_t = t
        for c in [c for c, p in self.profiles.items() if t - p["ts"] > PROFILE_TTL_S]:
            del self.profiles[c]
        ranked = sorted(self.profiles.items(), key=lambda kv: (-kv[1]["max"], kv[1]["ts"]))
        self.board = [(c, p["nick"], p["max"]) for c, p in ranked[:BOARD_SIZE]]
        self.asc = sorted(p["max"] for p in self.profiles.values())

    async def on_social(self, me, m):
        t = self.now()
        if t - me.last_social < 1.0:
            await self.safe_send(me, {"t": "social", "err": "slow"})
            return
        me.last_social = t
        code = str(m.get("code", ""))
        secret = str(m.get("secret", ""))[:64]
        if not CODE_RE.match(code) or len(secret) < 8:
            await self.safe_send(me, {"t": "social", "err": "bad"})
            return
        h = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        prof = self.profiles.get(code)
        if prof is not None and prof["h"] != h:
            await self.safe_send(me, {"t": "social", "err": "taken"})   # somebody else owns this code
            return
        if m.get("op") == "delete":                                      # the player stopped sharing
            self.profiles.pop(code, None)
            self.board_t = -1e9
            await self.safe_send(me, {"t": "social", "ok": True})
            return
        try:
            level = max(0, min(MAX_LEVEL, int(m.get("max", 0))))
        except (TypeError, ValueError):
            level = 0
        # anti-cheat: a level takes seconds to clear, so the number cannot jump (a new code may start anywhere reasonable)
        if prof is None:
            level = min(level, FIRST_UPLOAD_CAP)
        else:
            level = min(level, prof["max"] + 2 + int(max(0.0, self.wall() - prof["ts"]) / SECONDS_PER_LEVEL))
        if prof is None:
            if len(self.profiles) >= MAX_PROFILES:                       # forget the 10% that were seen longest ago
                old = sorted(self.profiles, key=lambda c: self.profiles[c]["ts"])[: MAX_PROFILES // 10]
                for c in old:
                    del self.profiles[c]
            prof = {"h": h, "nick": "", "max": 0, "ts": 0.0, "fr": []}
            self.profiles[code] = prof
        prof["nick"] = clean_nick(m.get("nick", ""))
        prof["max"] = level
        prof["ts"] = self.wall()
        friends = []
        flist = m.get("friends", [])
        mine = []
        if isinstance(flist, list):
            for fc in flist[:MAX_FRIENDS]:
                fc = str(fc)
                if not CODE_RE.match(fc) or fc == code:
                    continue
                mine.append(fc)
                fp = self.profiles.get(fc)
                if fp is None:
                    continue
                if code in fp.get("fr", ()):          # both added each other: the level may be shown
                    friends.append({"c": fc, "n": fp["nick"], "m": fp["max"]})
                else:                                  # only one side so far: just "this code exists"
                    friends.append({"c": fc, "p": True})
        prof["fr"] = mine
        self.refresh_board()
        board = [{"n": n, "m": lv, "me": c == code} for c, n, lv in self.board]
        rank = len(self.asc) - bisect.bisect_right(self.asc, level) + 1 if self.asc else 1
        await self.safe_send(me, {"t": "social", "ok": True, "friends": friends, "board": board,
                                  "rank": max(1, rank), "total": max(len(self.profiles), 1)})

    async def safe_send(self, p, d):
        try:
            await p.send(d)
        except Exception:
            pass

    async def start_match(self, a, b):
        room = {"over": False}
        a.opp, b.opp = b, a
        a.room = b.room = room
        for p in (a, b):
            p.ready = False
            p.rematch = False
            p.n = 0
        salt = random.randint(1, 99999)
        await self.safe_send(a, {"t": "match", "salt": salt, "d": a.diff})
        await self.safe_send(b, {"t": "match", "salt": salt, "d": a.diff})

    async def on_message(self, me, m):
        t = m.get("t")
        if t == "social":
            await self.on_social(me, m)
        elif t == "emote":
            if me.opp is not None and self.now() - me.last_emote >= 0.5:
                me.last_emote = self.now()
                try:
                    e = max(0, min(3, int(m.get("e", 0))))
                except (TypeError, ValueError):
                    e = 0
                await self.safe_send(me.opp, {"t": "emote", "e": e})
        elif t == "find":
            code = str(m.get("code", ""))[:8]
            try:
                me.diff = max(0, min(DIFFICULTIES - 1, int(m.get("d", 0))))   # 0 easy, 1 normal, 2 hard
            except (TypeError, ValueError):
                me.diff = 0
            if code:
                other = self.rooms.get(code)
                if str(m.get("mode", "join")) == "create":
                    if other is not None and other is not me:
                        await self.safe_send(me, {"t": "roomerr", "e": "exists"})     # that number is taken: pick another
                    else:
                        self.rooms[code] = me
                        await self.safe_send(me, {"t": "wait", "code": code})
                elif other is None or other is me:                                      # joining: only a room somebody made
                    await self.safe_send(me, {"t": "noroom"})
                else:
                    del self.rooms[code]
                    me.diff = other.diff                # a room is played on what its creator picked
                    await self.start_match(me, other)
            elif self.waiting.get(me.diff) is not None and self.waiting[me.diff] is not me:
                other = self.waiting.pop(me.diff)
                await self.start_match(me, other)
            else:
                self.waiting[me.diff] = me
                await self.safe_send(me, {"t": "wait"})
        elif t == "ready":
            me.ready = True
            me.h = int(m.get("h", 0))
            me.total = int(m.get("total", 0))
            if me.opp is not None and me.opp.ready:
                hs = [me.h, me.opp.h]
                start = self.now() + 3.0          # the phones count 3-2-1 first
                me.t0 = me.opp.t0 = start
                await self.safe_send(me, {"t": "go", "h": hs})
                await self.safe_send(me.opp, {"t": "go", "h": hs})
        elif t == "prog":
            if me.opp is None:
                return
            allowed = int(max(0.0, self.now() - me.t0) / MIN_SECONDS_PER_SNAKE) + 1
            n = max(me.n, min(int(m.get("n", 0)), me.total or int(m.get("total", 0)), allowed))
            me.n = n
            await self.safe_send(me.opp, {"t": "opp", "n": n, "total": me.total})
        elif t == "done":
            if me.opp is None or me.room is None or me.room["over"]:
                return
            me.room["over"] = True
            # honest = the reported progress really reached the end AND it was not impossibly fast
            honest = me.n >= me.total and (self.now() - me.t0) >= MIN_SECONDS_PER_SNAKE * max(0, me.total - 1)
            await self.safe_send(me, {"t": "end", "win": honest})
            await self.safe_send(me.opp, {"t": "end", "win": not honest})
        elif t == "rematch":
            if me.opp is None or me.room is None or not me.room["over"]:
                return
            me.rematch = True
            if me.opp.rematch:
                await self.start_match(me, me.opp)

    async def on_close(self, me):
        for d, p in list(self.waiting.items()):
            if p is me:
                del self.waiting[d]
        for code, p in list(self.rooms.items()):
            if p is me:
                del self.rooms[code]
        opp = me.opp
        if opp is not None:
            me.opp = None
            opp.opp = None
            if me.room is not None and not me.room["over"]:
                me.room["over"] = True
                await self.safe_send(opp, {"t": "opp_left"})
            else:
                await self.safe_send(opp, {"t": "opp_gone"})   # after a finished race: no rematch possible


hub = Hub()


async def handler(ws):
    me = Player(lambda d: ws.send(json.dumps(d)))
    try:
        async for raw in ws:
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            if isinstance(m, dict):
                if m.get("t") == "leave":
                    break
                await hub.on_message(me, m)
    finally:
        await hub.on_close(me)


def save_profiles(path):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(hub.profiles, f)
    os.replace(tmp, path)


def load_profiles(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for c, p in data.items():
                if CODE_RE.match(c) and isinstance(p, dict) and all(k in p for k in ("h", "nick", "max", "ts")):
                    p.setdefault("fr", [])
                    hub.profiles[c] = p
            print("loaded", len(hub.profiles), "profiles")
    except (OSError, ValueError):
        pass


async def saver(path):
    while True:
        await asyncio.sleep(60)
        try:
            save_profiles(path)
        except OSError:
            pass


async def health(connection, request):
    """A plain web request (UptimeRobot, the game waking the server) gets "200 ok"; real websocket connections pass through."""
    from http import HTTPStatus
    if isinstance(connection, str):                     # old websockets API: (path, request_headers)
        if "websocket" in (request.get("Upgrade") or "").lower():
            return None
        return HTTPStatus.OK, [], b"ok\n"
    headers = getattr(request, "headers", None)
    if headers is not None and "websocket" in (headers.get("Upgrade") or "").lower():
        return None
    return connection.respond(HTTPStatus.OK, "ok\n")


async def main():
    import websockets
    port = int(os.environ.get("PORT", "8765"))
    path = os.environ.get("PROFILES_FILE", "")       # set it where the disk survives restarts (not on the free Render plan)
    if path:
        load_profiles(path)
        asyncio.create_task(saver(path))
    async with websockets.serve(handler, "0.0.0.0", port, process_request=health):
        print("relay server on port", port)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
