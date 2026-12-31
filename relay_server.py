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
import signal
import time

import store

try:
    import push_fcm
except ImportError:
    push_fcm = None

DIFFICULTIES = 3               # easy / normal / hard race boards (the phones know which level each one is)
MIN_SECONDS_PER_SNAKE = 0.10   # nobody can clear snakes faster than this (anti-cheat)

# ---- friends + top list + cards: kept in memory and saved through store.py, so they survive restarts.
CODE_RE = re.compile(r"^[0-9]{8}$")
MAX_PROFILES = 100000
MAX_FRIENDS = 100
TEAM_SIZE = 30
MAX_TEAMS = 20000
BOARD_SIZE = 20
BOARD_REFRESH_S = 20.0
PROFILE_TTL_S = 90 * 24 * 3600.0
MAX_LEVEL = 100000
FIRST_UPLOAD_CAP = 3000          # the highest level a brand-new code may start with
ONLINE_S = 180.0                    # seen this recently = shown as online (the game says hello every minute)
SECONDS_PER_LEVEL = 5.0          # after that at most one more level per 5 seconds since the last upload


HISTORY_SIZE = 10                # race results kept per player
MAX_SCORE = 10000000
INVITE_TTL_S = 120.0             # a race invitation is valid this long
REQUEST_PUSH_GAP_S = 3600.0      # at most one "friend request" push per pair and hour
INVITE_PUSH_GAP_S = 30.0
CATEGORIES = ("max", "es", "w", "bs")   # level, endless score, online wins, level win streak
PUSH_TEXT = {
    "request": {"zht": "%s 想加你為好友", "ms": "%s mahu jadi rakan anda", "id": "%s ingin berteman dengan Anda", "vi": "%s muốn kết bạn với bạn", "es": "%s quiere ser tu amigo", "pt": "%s quer ser seu amigo", "ru": "%s хочет дружить с вами", "hi": "%s आपका दोस्त बनना चाहते हैं", "ar": "%s يريد أن يكون صديقك", "ja": "%sさんからフレンド申請です", "ko": "%s 님이 친구를 신청했어요", "th": "%s ขอ​เป็นเพื่อน​กับ​คุณ", "fr": "%s veut être votre ami", "de": "%s möchte mit dir befreundet sein", "zh": "%s 想加你为好友", "en": "%s wants to be your friend"},
    "accept": {"zht": "你和 %s 已經是好友了", "ms": "Anda dan %s kini berkawan", "id": "Anda dan %s sekarang berteman", "vi": "Bạn và %s đã là bạn bè", "es": "Tú y %s ya sois amigos", "pt": "Você e %s agora são amigos", "ru": "Вы и %s теперь друзья", "hi": "अब आप और %s दोस्त हैं", "ar": "أنت و%s صديقان الآن", "ja": "%sさんとフレンドになりました", "ko": "%s 님과 친구가 됐어요", "th": "คุณ​กับ %s เป็นเพื่อน​กัน​แล้ว", "fr": "Vous êtes maintenant ami avec %s", "de": "Du und %s seid jetzt befreundet", "zh": "你和 %s 已经是好友了", "en": "You and %s are friends now"},
    "invite": {"zht": "%s 邀請你聯機對戰！", "ms": "%s mengajak anda berlumba atas talian!", "id": "%s mengajak Anda balapan online!", "vi": "%s mời bạn đua trực tuyến!", "es": "¡%s te reta a una carrera en línea!", "pt": "%s chama você para uma corrida online!", "ru": "%s зовёт вас на гонку онлайн!", "hi": "%s ने आपको ऑनलाइन रेस के लिए बुलाया!", "ar": "%s يدعوك إلى سباق مباشر!", "ja": "%sさんから通信対戦の招待です！", "ko": "%s 님이 온라인 대전에 초대했어요!", "th": "%s ชวน​คุณ​แข่ง​ออนไลน์!", "fr": "%s vous invite à un duel en ligne !", "de": "%s lädt dich zu einem Online-Duell ein!", "zh": "%s 邀请你联机对战！", "en": "%s invites you to an online race!"},
}


def num(v, top):
    try:
        return max(0, min(top, int(v)))
    except (TypeError, ValueError, OverflowError):
        return 0


def clean_history(v):
    out = []
    if isinstance(v, list):
        for e in v[:HISTORY_SIZE]:
            if isinstance(e, dict):
                out.append({"o": clean_nick(e.get("o", "")), "w": bool(e.get("w")),
                            "d": num(e.get("d"), DIFFICULTIES - 1), "t": num(e.get("t"), 2 ** 33)})
    return out


def public(p):
    """What other players may see of a profile."""
    return {"n": p["nick"], "m": p["max"], "s": p.get("streak", 0), "d": int(p.get("first", p["ts"]) // 86400),
            "w": p.get("w", 0), "l": p.get("l", 0), "bs": p.get("bs", 0), "es": p.get("es", 0), "hist": p.get("hist", []),
            "dd": p.get("dd", 0), "dt": p.get("dt", 0),
            "wk": p.get("wk", 0), "wn": p.get("wn", 0), "pw": p.get("pw", 0), "pn": p.get("pn", 0),
            "seen": int(p.get("ts", 0)), "on": 1 if time.time() - p.get("ts", 0) < ONLINE_S else 0}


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
        self.bet = 0              # coins this player is willing to stake
        self.nick = "Snake"       # the name shown to the opponent
        self.last_emote = -1e9
        self.last_social = -1e9   # rate limit of the social messages


class Hub:
    def __init__(self):
        self.waiting = {}         # difficulty -> the random-queue player
        self.rooms = {}           # friend code -> waiting player
        self.profiles = {}        # 8-digit friend code -> {"h": hash of the secret, "nick", "max", "ts"}
        self.salt = os.urandom(8).hex()   # makes the short ids of the Top list impossible to turn back into friend codes
        self.pids = {}            # short id (Top list) -> friend code
        self.incoming = {}        # friend code -> codes of the players who put it on their friend list
        self.board_t = -1e9
        self.board = []           # top list, cached
        self.asc = []             # all levels, ascending, cached (for the rank)
        self.boards = {k: [] for k in CATEGORIES}   # category -> [codes], cached
        self.asc_by = {k: [] for k in CATEGORIES}
        self.invites = {}         # invited code -> {inviter code: {"room", "player", "ts"}}
        self.pushed = {}          # (kind, from, to) -> time of the last push
        self.tasks = set()
        self.asks = {}            # friend code -> [card, expires (wall clock: it must survive a restart)]
        self.gifts = {}           # friend code -> [[gift id, card], ...] not yet confirmed by that phone
        self.sent = {}            # friend code -> ids of its last successful gives (a retried give counts once)
        self.card_lock = asyncio.Lock()
        self.teams = {}           # 6-digit id -> {"name", "members": [codes]}; the first member is the leader

    def now(self):
        return time.monotonic()

    def wall(self):
        return time.time()

    def pid(self, code):
        return hashlib.sha256((self.salt + code).encode("utf-8")).hexdigest()[:10]

    def forget(self, code):
        p = self.profiles.pop(code, None)
        if p is not None:
            for c in p.get("fr", ()):
                self.incoming.get(c, set()).discard(code)
        self.incoming.pop(code, None)
        self.invites.pop(code, None)
        self.asks.pop(code, None)
        self.gifts.pop(code, None)
        self.sent.pop(code, None)
        self.team_leave(code)
        for inv in self.invites.values():
            inv.pop(code, None)

    def push(self, token, title, body, code, ttl="120s"):
        """Send a phone notification in the background (tests replace this)."""
        if push_fcm is None or not push_fcm.enabled:
            return

        async def job():
            if not await asyncio.to_thread(push_fcm.send, token, title, body, ttl):
                p = self.profiles.get(code)
                if p is not None and p.get("tok") == token:
                    p["tok"] = ""
        t = asyncio.get_running_loop().create_task(job())
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    def notify(self, kind, src, dst, gap):
        a, b = self.profiles.get(src), self.profiles.get(dst)
        if a is None or b is None or not b.get("tok"):
            return
        t = self.now()
        if t - self.pushed.get((kind, src, dst), -1e9) < gap:
            return
        if len(self.pushed) > 20000:
            self.pushed.clear()
        self.pushed[(kind, src, dst)] = t
        self.push(b["tok"], "MyHome SnakeLock", PUSH_TEXT[kind].get(str(b.get("lang")), PUSH_TEXT[kind]["en"]) % a["nick"], dst,
                  "120s" if kind == "invite" else "259200s")   # an invitation is only useful now, a friend request can wait 3 days

    def requests_for(self, code):
        mine = set(self.profiles[code].get("fr", ()))
        out = []
        for r in sorted(self.incoming.get(code, ())):
            rp = self.profiles.get(r)
            if rp is not None and r not in mine and len(out) < 20:
                out.append({"c": r, "n": rp["nick"], "m": rp["max"]})
        return out

    def invites_for(self, code):
        out = []
        inv = self.invites.get(code, {})
        for src, i in list(inv.items()):
            p = self.profiles.get(src)
            # gone when the inviter left the room, somebody joined it, or it is too old
            if p is None or self.rooms.get(i["room"]) is not i["player"] or self.now() - i["ts"] > INVITE_TTL_S:
                del inv[src]
                continue
            out.append({"c": src, "n": p["nick"], "room": i["room"], "d": i["player"].diff})
        return out

    def invite(self, me, m):
        """The creator of a room asks one friend (they added each other) to join it."""
        src, dst = str(m.get("me", "")), str(m.get("invite", ""))
        a, b = self.profiles.get(src), self.profiles.get(dst)
        if a is None or b is None or src == dst:
            return
        if a["h"] != hashlib.sha256(str(m.get("secret", ""))[:64].encode("utf-8")).hexdigest():
            return
        if dst not in a.get("fr", ()) or src not in b.get("fr", ()):
            return
        self.invites.setdefault(dst, {})[src] = {"room": str(m.get("code", ""))[:8], "player": me, "ts": self.now()}
        self.notify("invite", src, dst, INVITE_PUSH_GAP_S)

    def set_friends(self, code, new):
        old = set(self.profiles[code].get("fr", ()))
        new = set(new)
        for c in old - new:
            self.incoming.get(c, set()).discard(code)
        for c in new - old:
            self.incoming.setdefault(c, set()).add(code)
        self.profiles[code]["fr"] = sorted(new)

    def refresh_board(self):
        t = self.wall()
        if t - self.board_t < BOARD_REFRESH_S:
            return
        self.board_t = t
        for c in [c for c, p in self.profiles.items() if t - p["ts"] > PROFILE_TTL_S]:
            self.forget(c)
        ranked = sorted(self.profiles.items(), key=lambda kv: (-kv[1]["max"], kv[1]["ts"]))
        self.board = [(c, p["nick"], p["max"], p.get("streak", 0), int(p.get("first", p["ts"]) // 86400)) for c, p in ranked[:BOARD_SIZE]]
        for k in CATEGORIES:
            have = [(c, p) for c, p in self.profiles.items() if k == "max" or p.get(k, 0) > 0]
            have.sort(key=lambda kv: (-kv[1].get(k, 0), kv[1]["ts"]))
            self.boards[k] = [c for c, _ in have[:BOARD_SIZE]]
            self.asc_by[k] = sorted(p.get(k, 0) for _, p in have)
        self.pids = {self.pid(c): c for k in CATEGORIES for c in self.boards[k]}
        self.asc = self.asc_by["max"]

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
            self.forget(code)
            self.board_t = -1e9
            if store.enabled:                                            # deleted data must not come back
                try:
                    await asyncio.to_thread(store.save, "profiles", json.dumps(self.profiles))
                    await asyncio.to_thread(store.save, "cards", self.cards_json())
                    await asyncio.to_thread(store.save, "teams", json.dumps(self.teams))
                except Exception as e:
                    print("delete save failed:", e)
            await self.safe_send(me, {"t": "social", "ok": True})
            return
        if m.get("op") == "poll":                                        # "anything new for me?" changes nothing
            if prof is None:                                             # the server restarted: send everything again
                await self.safe_send(me, {"t": "social", "ok": True, "v": 2, "poll": True, "resync": True})
                return
            await self.safe_send(me, {"t": "social", "ok": True, "v": 2, "poll": True,
                                      "requests": self.requests_for(code), "invites": self.invites_for(code)})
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
        known = prof is not None          # only a known player triggers pushes (not a re-upload after a restart)
        # race record: may only grow, and not faster than races can be played
        if prof is None:
            w_cap = l_cap = FIRST_UPLOAD_CAP
            w_old = l_old = bs_old = es_old = 0
        else:
            w_old, l_old, bs_old, es_old = prof.get("w", 0), prof.get("l", 0), prof.get("bs", 0), prof.get("es", 0)
            step = 2 + int(max(0.0, self.wall() - prof["ts"]) / SECONDS_PER_LEVEL)
            w_cap, l_cap = w_old + step, l_old + step
        wins = max(w_old, num(m.get("w"), w_cap))
        losses = max(l_old, num(m.get("l"), l_cap))
        best_streak = max(bs_old, num(m.get("bs"), level))              # a streak cannot be longer than the levels
        endless = max(es_old, num(m.get("es"), MAX_SCORE))
        if prof is None:
            if len(self.profiles) >= MAX_PROFILES:                       # forget the 10% that were seen longest ago
                old = sorted(self.profiles, key=lambda c: self.profiles[c]["ts"])[: MAX_PROFILES // 10]
                for c in old:
                    self.forget(c)
            prof = {"h": h, "nick": "", "max": 0, "ts": 0.0, "fr": [], "first": self.wall(), "streak": 0}
            self.profiles[code] = prof
        prof["nick"] = clean_nick(m.get("nick", ""))
        prof["max"] = level
        prof["ts"] = self.wall()
        prof["w"], prof["l"], prof["bs"], prof["es"] = wins, losses, best_streak, endless
        if "dd" in m:
            prof["dd"], prof["dt"] = num(m.get("dd"), 2 ** 31), num(m.get("dt"), 86400)
        if "wk" in m:
            for k in ("wk", "wn", "pw", "pn"):
                prof[k] = num(m.get(k), 100000)
        if "hist" in m:
            prof["hist"] = clean_history(m.get("hist"))
        if "push" in m:
            tok = str(m.get("push", ""))
            prof["tok"] = tok if len(tok) <= 4096 else ""
            if tok:                                                      # one phone, one profile
                for c, p in self.profiles.items():
                    if c != code and p.get("tok") == tok:
                        p["tok"] = ""
        if "lang" in m:
            prof["lang"] = str(m.get("lang")) if str(m.get("lang")) in PUSH_TEXT["invite"] else "en"
        try:
            prof["streak"] = max(0, min(5000, int(m.get("streak", 0))))
        except (TypeError, ValueError):
            prof["streak"] = 0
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
                    friends.append(dict(public(fp), c=fc))
                else:                                  # only one side so far: just "this code exists"
                    friends.append({"c": fc, "p": True})
        # "befriend" from the Top list: the short id is turned into the code and put on this player's list
        added = ""
        if m.get("op") == "befriend":
            target = self.pids.get(str(m.get("pid", "")))
            if target is not None and target != code and target in self.profiles:
                added = target
                if target not in mine and len(mine) < MAX_FRIENDS:
                    mine.append(target)
                    fp = self.profiles[target]
                    friends.append({"c": target, "p": True} if code not in fp.get("fr", ()) else {"c": target, "n": fp["nick"], "m": fp["max"]})
        before = set(prof.get("fr", ()))
        self.set_friends(code, mine)
        if known:
            for c in set(mine) - before:
                other = self.profiles.get(c)
                if other is not None:
                    self.notify("accept" if code in other.get("fr", ()) else "request", code, c, REQUEST_PUSH_GAP_S)
        # players who put this code on their list but are not on ours yet: friend requests (accept = add their code too)
        requests = self.requests_for(code)
        self.refresh_board()
        board = [{"n": n, "m": lv, "me": c == code, "p": self.pid(c), "s": st, "d": dd} for c, n, lv, st, dd in self.board]
        rank = len(self.asc) - bisect.bisect_right(self.asc, level) + 1 if self.asc else 1
        reply = {"t": "social", "ok": True, "v": 2, "friends": friends, "board": board,
                 "rank": max(1, rank), "total": max(len(self.profiles), 1), "requests": requests, "added": added}
        if num(m.get("v"), 99) >= 2:          # old game versions have a small receive buffer: do not send them more
            boards, who, ranks = {}, {}, {}
            for k in CATEGORIES:
                rows = []
                for c in self.boards[k]:
                    p = self.profiles.get(c)
                    if p is None:
                        continue
                    pid = self.pid(c)
                    rows.append({"p": pid, "n": p["nick"], "v": p.get(k, 0), "me": c == code, "fr": c in prof.get("fr", ())})
                    who[pid] = public(p)
                boards[k] = rows
                mine_v = prof.get(k, 0)
                if k == "max" or mine_v > 0:
                    ranks[k] = len(self.asc_by[k]) - bisect.bisect_right(self.asc_by[k], mine_v) + 1
            reply.update({"boards": boards, "who": who, "ranks": {k: max(1, r) for k, r in ranks.items()},
                          "invites": self.invites_for(code)})
        await self.safe_send(me, reply)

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
        bet = min(a.bet, b.bet)                              # the smaller stake, so both can pay it
        await self.safe_send(a, {"t": "match", "salt": salt, "d": a.diff, "bet": bet, "opp": b.nick, "oppw": getattr(b, "wins", -1)})
        await self.safe_send(b, {"t": "match", "salt": salt, "d": a.diff, "bet": bet, "opp": a.nick, "oppw": getattr(a, "wins", -1)})

    async def on_cards(self, me, m):
        code, secret = str(m.get("code", "")), str(m.get("secret", ""))[:64]
        if not CODE_RE.match(code) or len(secret) < 8:
            return await self.safe_send(me, {"t": "cards", "err": "bad"})
        h = hashlib.sha256(secret.encode()).hexdigest()
        prof = self.profiles.get(code)
        if prof is None or prof["h"] != h:          # must have gone online once ("social") first
            return await self.safe_send(me, {"t": "cards", "err": "auth"})
        async with self.card_lock:
            before = self.cards_json()
            res = self.card_op(code, prof, m)
            if store.enabled and self.cards_json() != before:
                try:                                  # saved BEFORE the phone hears "ok"
                    await asyncio.to_thread(store.save, "cards", self.cards_json())
                except Exception as e:
                    print("card save failed:", e)
                    self.load_cards(json.loads(before))
                    res = {"t": "cards", "op": m.get("op"), "err": "busy"}
        await self.safe_send(me, res)

    def cards_json(self):
        return json.dumps({"asks": self.asks, "gifts": self.gifts, "sent": self.sent})

    def load_cards(self, d):
        self.asks, self.gifts = d.get("asks", {}), d.get("gifts", {})
        self.sent = d.get("sent", {})

    # ------------------------------------------------------------ teams
    def team_of(self, code):
        for tid, t in self.teams.items():
            if code in t["members"]:
                return tid
        return None

    def team_leave(self, code):
        tid = self.team_of(code)
        if tid is not None:
            self.teams[tid]["members"].remove(code)
            if not self.teams[tid]["members"]:
                del self.teams[tid]

    def mates(self, code):
        tid = self.team_of(code)
        return [] if tid is None else [c for c in self.teams[tid]["members"] if c != code and c in self.profiles]

    def team_view(self, code):
        tid = self.team_of(code)
        res = {"t": "team", "ok": True, "team": None, "open": []}
        if tid is None:
            rows = [(k, t) for k, t in self.teams.items() if len(t["members"]) < TEAM_SIZE]
            rows.sort(key=lambda kv: -len(kv[1]["members"]))
            res["open"] = [{"id": k, "n": t["name"], "c": len(t["members"])} for k, t in rows[:10]]
            return res
        t = self.teams[tid]
        members = []
        for i, c in enumerate(t["members"]):
            p = self.profiles.get(c)
            if p is not None:     # no friend codes here: team mates are not automatically friends
                members.append({"p": self.pid(c), "n": p["nick"], "m": p["max"], "me": c == code, "lead": i == 0,
                                "wk": p.get("wk", 0), "wn": p.get("wn", 0),
                                "on": 1 if self.wall() - p.get("ts", 0) < ONLINE_S else 0})
        res["team"] = {"id": tid, "name": t["name"], "size": TEAM_SIZE, "members": members}
        return res

    def team_op(self, code, m):
        op, err = m.get("op"), ""
        if op == "create" and self.team_of(code) is None:
            if len(self.teams) >= MAX_TEAMS:
                err = "full"
            else:
                tid = "%06d" % random.randrange(1000000)
                while tid in self.teams:
                    tid = "%06d" % random.randrange(1000000)
                self.teams[tid] = {"name": clean_nick(m.get("name", "")), "members": [code]}
        elif op == "join" and self.team_of(code) is None:
            t = self.teams.get(str(m.get("id", "")))
            if t is None:
                err = "noteam"
            elif len(t["members"]) >= TEAM_SIZE:
                err = "full"
            else:
                t["members"].append(code)
        elif op == "leave":
            self.team_leave(code)
        elif op == "kick":
            tid = self.team_of(code)
            if tid is not None and self.teams[tid]["members"][0] == code:
                for c in self.teams[tid]["members"][1:]:
                    if self.pid(c) == str(m.get("pid", "")):
                        self.teams[tid]["members"].remove(c)
                        break
        res = self.team_view(code)
        if err:
            res["err"] = err
        return res

    async def on_team(self, me, m):
        code, secret = str(m.get("code", "")), str(m.get("secret", ""))[:64]
        if not CODE_RE.match(code) or len(secret) < 8:
            return await self.safe_send(me, {"t": "team", "err": "bad"})
        h = hashlib.sha256(secret.encode()).hexdigest()
        prof = self.profiles.get(code)
        if prof is None or prof["h"] != h:
            return await self.safe_send(me, {"t": "team", "err": "auth"})
        async with self.card_lock:
            before = json.dumps(self.teams)
            res = self.team_op(code, m)
            if store.enabled and json.dumps(self.teams) != before:
                try:
                    await asyncio.to_thread(store.save, "teams", json.dumps(self.teams))
                except Exception as e:
                    print("team save failed:", e)
                    self.teams = json.loads(before)
                    res = {"t": "team", "err": "busy"}
        await self.safe_send(me, res)

    def mutual(self, a, b):
        pa, pb = self.profiles.get(a), self.profiles.get(b)
        return bool(a != b and pa and pb and b in pa.get("fr", ()) and a in pb.get("fr", ()))

    def card_op(self, code, prof, m):
        op, card, res = m.get("op"), m.get("card"), {"t": "cards", "op": m.get("op")}
        valid = type(card) is int and 0 <= card < 60
        now = self.wall()
        if op == "ask" and valid:
            a = self.asks.get(code)                   # one open request per player, 24 h
            if not a or a[0] != card or a[1] - now < 82800:   # repeated taps do not write to the database
                self.asks[code] = [card, now + 86400]
        elif op == "give" and valid:
            to = str(m.get("to", ""))
            mate = False
            if to.startswith("p:"):
                to = next((c for c in self.mates(code) if self.pid(c) == to[2:]), "")
                mate = to != ""
            a = self.asks.get(to)
            rid = res["rid"] = str(m.get("rid", ""))[:24]
            if rid and rid in self.sent.get(code, []):    # the first "ok" got lost on the way
                res.update(ok=True, card=card)
                return res
            res["ok"] = bool((mate or self.mutual(code, to)) and a and a[0] == card and a[1] > now)
            res["card"] = card
            if res["ok"]:
                del self.asks[to]
                if rid:
                    self.sent[code] = (self.sent.get(code, []) + [rid])[-20:]
                self.gifts.setdefault(to, []).append([os.urandom(6).hex(), card])
        elif op in ("sync", "ack"):
            if op == "ack":
                done = set(map(str, list(m.get("ids", []))))
                left = [g for g in self.gifts.get(code, []) if g[0] not in done]
            else:
                waiting = self.gifts.get(code, [])
                res["gifts"] = [g[1] for g in waiting]
                res["ids"] = [g[0] for g in waiting]
                left = waiting if m.get("ack") else []    # old game versions cannot confirm
                flist = m.get("friends", [])
                res["asks"] = [[f, self.asks[f][0]] for f in map(str, flist[:100] if isinstance(flist, list) else [])
                               if f in self.asks and self.asks[f][1] > now and self.mutual(code, f)]
                seen = {a[0] for a in res["asks"]}
                res["asks"] += [["p:" + self.pid(f), self.asks[f][0], self.profiles[f]["nick"]] for f in self.mates(code)
                                if f not in seen and f in self.asks and self.asks[f][1] > now]
            if left:
                self.gifts[code] = left
            else:
                self.gifts.pop(code, None)
        return res

    async def on_message(self, me, m):
        if m.get("t") == "team":
            return await self.on_team(me, m)
        if m.get("t") == "cards":
            return await self.on_cards(me, m)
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
            me.nick = clean_nick(m.get("nick", ""))
            try:
                me.bet = max(0, min(100000, int(m.get("bet", 0))))
            except (TypeError, ValueError):
                me.bet = 0
            try:
                me.wins = max(-1, min(999999, int(m.get("w", -1))))   # shown to the opponent before the race
            except (TypeError, ValueError):
                me.wins = -1
            if code:
                other = self.rooms.get(code)
                if str(m.get("mode", "join")) == "create":
                    if other is not None and other is not me:
                        await self.safe_send(me, {"t": "roomerr", "e": "exists"})     # that number is taken: pick another
                    else:
                        self.rooms[code] = me
                        if m.get("invite"):
                            self.invite(me, m)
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
            me.h = num(m.get("h"), 2 ** 62)
            me.total = num(m.get("total"), 100000)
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
            n = max(me.n, min(num(m.get("n"), 100000), me.total or num(m.get("total"), 100000), allowed))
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
            first_ask = not me.rematch
            me.rematch = True
            if first_ask and not me.opp.rematch:
                await self.safe_send(me.opp, {"t": "opp_rematch"})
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


def load_data():
    hub.load_cards(store.load("cards") or {})
    hub.teams = store.load("teams") or {}
    hub.salt = store.load("salt") or hub.salt
    store.save("salt", json.dumps(hub.salt))
    for c, p in (store.load("profiles") or {}).items():
        if CODE_RE.match(c) and isinstance(p, dict) and all(k in p for k in ("h", "nick", "max", "ts")):
            p.setdefault("first", p["ts"])
            p.setdefault("streak", 0)
            hub.profiles[c] = p
            for f in p.setdefault("fr", []):
                hub.incoming.setdefault(f, set()).add(c)
    print("loaded", len(hub.profiles), "profiles")


async def saver():
    last = None
    while True:
        await asyncio.sleep(300)
        text = json.dumps(hub.profiles)
        if text != last:
            try:
                await asyncio.to_thread(store.save, "profiles", text)
                last = text
            except Exception as e:
                print("profile save failed:", e)


async def health(connection, request):
    """A plain web request (UptimeRobot, the game waking the server) gets "200 ok"; real websocket connections pass through."""
    from http import HTTPStatus
    path = connection if isinstance(connection, str) else getattr(request, "path", "")
    if path.split("?")[0] == "/events":                 # holiday events: edit events.json, redeploy, done
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "events.json"), "rb") as f:
                data = f.read()
        except OSError:
            data = b'{"events": []}'
        if isinstance(connection, str):
            return HTTPStatus.OK, [("Content-Type", "application/json")], data
        return connection.respond(HTTPStatus.OK, data.decode("utf-8"))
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
    stop = asyncio.Event()
    if store.enabled:
        load_data()
        keep = asyncio.create_task(saver())
    else:
        print("WARNING: no storage configured, data is lost on restart")
    try:                                        # the host sends SIGTERM before sleeping or redeploying
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    except NotImplementedError:
        pass
    async with websockets.serve(handler, "0.0.0.0", port, process_request=health):
        print("relay server on port", port)
        await stop.wait()
    if store.enabled:
        store.save("profiles", json.dumps(hub.profiles))


if __name__ == "__main__":
    asyncio.run(main())
