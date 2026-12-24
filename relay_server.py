"""Relay server for the online race of Snake Lock.

It pairs two players (random queue or a 4-digit friend room code) and passes progress messages between them.
The game itself runs on the phones; the server only checks that nobody reports impossible progress.
  pip install websockets
  python relay_server.py            (listens on $PORT, default 8765)
Put it behind TLS (Render, Railway, Fly.io, Caddy, nginx ...) and use the wss:// address as MP_URL in main.gd.
"""
import asyncio
import json
import os
import random
import time

MIN_SECONDS_PER_SNAKE = 0.10   # nobody can clear snakes faster than this (anti-cheat)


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


class Hub:
    def __init__(self):
        self.waiting = None       # the random-queue player
        self.rooms = {}           # friend code -> waiting player

    def now(self):
        return time.monotonic()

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
        await self.safe_send(a, {"t": "match", "salt": salt})
        await self.safe_send(b, {"t": "match", "salt": salt})

    async def on_message(self, me, m):
        t = m.get("t")
        if t == "find":
            code = str(m.get("code", ""))[:8]
            if code:
                other = self.rooms.get(code)
                if other is not None and other is not me:
                    del self.rooms[code]
                    await self.start_match(me, other)
                else:
                    self.rooms[code] = me
                    await self.safe_send(me, {"t": "wait", "code": code})
            elif self.waiting is not None and self.waiting is not me:
                other, self.waiting = self.waiting, None
                await self.start_match(me, other)
            else:
                self.waiting = me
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
            honest = (self.now() - me.t0) >= MIN_SECONDS_PER_SNAKE * max(0, me.total - 1)
            await self.safe_send(me, {"t": "end", "win": honest})
            await self.safe_send(me.opp, {"t": "end", "win": not honest})
        elif t == "rematch":
            if me.opp is None or me.room is None or not me.room["over"]:
                return
            me.rematch = True
            if me.opp.rematch:
                await self.start_match(me, me.opp)

    async def on_close(self, me):
        if self.waiting is me:
            self.waiting = None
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


async def main():
    import websockets
    port = int(os.environ.get("PORT", "8765"))
    async with websockets.serve(handler, "0.0.0.0", port):
        print("relay server on port", port)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
