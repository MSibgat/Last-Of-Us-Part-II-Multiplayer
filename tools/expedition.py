"""EXPEDITION game mode (Seattle, Day One) - daemon side.

The large-map mode of the overhaul, built for the Seattle downtown hub (tools/maps/sp_maps.json "seattle-hub"). It is NOT a battle royale with a
shrinking circle: nothing in The Last of Us closes a ring around you. It is a supply run, and the pressure is the city.

The story: Seattle, the first day of the WLF's push downtown. Between the WLF lines and the Seraphite woods lies the old FEDRA quarantine zone,
its caches unclaimed. Every player's clan (the twelve-week clan of tools/clan.py, WLF or Seraphite) sends a crew of two or three into it at noon to
bring home what the camp needs. Other crews want the same shelves. Whatever a crew carries out before dark becomes the clan's supplies for that
day (clan.apply_match bottles=); whatever it carries when it dies lies in the street for somebody else.

What pushes the crews instead of a circle:
  * THE DAY.   The run lasts DAY_SECS, noon to dark (in-world 12:00 -> 21:00). The light goes noon -> afternoon -> dusk -> dark, and the infected
               get bolder with it: more of them alive at once, faster arrivals, clickers from the afternoon, stalkers after dark.
  * NOISE.     Clients report their own loud moments (an unsuppressed shot, an explosion) with the district they happened in. Noise is heat; heat
               fades. The host is told the hottest district (hot=) to spawn there, and a district past HORDE_HEAT calls a horde (a burst of
               runners over the usual pace). Stealth is the safe way through; a firefight is heard all over downtown.
  * THE WAY OUT. There is no last-man-standing. EXITS (a crew's ride home: the truck under the freeway, the boat at the waterfront, the tunnel
               south, the roof of the courthouse) open one after another at seeded times, each for EXIT_WINDOW s, the last one until dark. A player
               gets out by holding an open exit for EXTRACT_SECS (the engine running is noise too, so a waiting ride draws infected and other
               crews). Out = the carried pack is banked. Still in the city when the light is gone = lost: the pack is gone with them.
  * THE CACHES. CACHES item spots hold supplies: street finds (1), building stashes (2), and FEDRA lockers (4 + one mask filter) in the sealed,
               spore-filled interiors (TLOU canon: breathing spores without a mask turns you; there is no cure). A filter buys FILTER_SECS of air
               in the spores. A pack holds PACK_MAX supplies; a cache keeps what did not fit.
  * NO RESPAWN. Downed players can be revived by their crew (the engine's own downed state). Killed = out of the run; the pack drops as a bag
               (bottle bag, radar blip, first claim wins: tools/ext/itemspots.c) that anybody can take.

Winning is bringing supplies home: crews rank by what they banked (board=), so every crew can do well, and a crew that fights everybody may
bring home nothing. Crews are formed from the clans' sides (WLF with WLF, Seraphite with Seraphite where the numbers allow).

The server is the authority for the day, the crews, the caches, every pack and the infected budget; it never sees positions. The match host runs
the infected (the infected.c machinery, same kinds and want= format as tools/infected.py).

Ops (t2r-ext's own short TCP connection, like Survivors / Infected):
  ext -> server  0xA4 [64B token][u8 sub][u16 seq][args]
                 sub 0 poll
                 sub 1 we died (killed, not downed)
                 sub 2 looted        [u16 id]            id < DROP_BASE = cache index, >= DROP_BASE = a dead player's pack
                 sub 3 at an exit    [u8 exit]           sent every poll while standing in an open exit's area
                 sub 4 noise         [u8 district][u8 level 1..3]
                 sub 5 spawned (host)[u8 kind][u16 id]
                 sub 6 killed        [u16 id]            an infected
                 sub 7 used a filter
  server -> ext  0xA5 ASCII "k=v k=v ..." (_text); on=0 = not an Expedition match

Settings (daemon env): T2R_EXP_DAY_SECS (1080), T2R_EXP_FIRST_SECS (20), T2R_EXP_EXTRACT_SECS (20), T2R_EXP_EXIT_WINDOW (150),
T2R_EXP_CACHES (40), T2R_EXP_PACK_MAX (8), T2R_EXP_CAP_MAX (16), T2R_INF_KINDS (as tools/infected.py).
Pure logic, no sockets: tools/tests/test_expedition.py drives it with a fake clock.
"""
import os
import random
import threading
import time

import infected

OP_REQ, OP_REPLY = 0xA4, 0xA5
SUB_POLL, SUB_DIED, SUB_LOOT, SUB_AT_EXIT, SUB_NOISE, SUB_SPAWNED, SUB_KILLED, SUB_FILTER = range(8)
MODE = "expedition"
KINDS = infected.KINDS
PRESENT_SECS = 10.0
GONE_SECS = 30.0                   # silent this long after the drop-in = gone (left / crashed): out of the run, the pack is lost
DROP_BASE = 0x400

# The hub's districts (the client maps its position to one of these from the map's bounds; tools/maps/sp_maps.json seattle-hub "areas")
DISTRICTS = ("downtown-north", "downtown-south", "downtown-low", "skyscrapers", "bank", "synagogue", "courthouse", "freeway", "hotel")
# The ways out: (radio name, district). The seed picks the order they open in.
EXITS = (("THE TRUCK UNDER THE FREEWAY", "freeway"), ("THE BOAT AT THE WATERFRONT", "downtown-low"),
         ("THE TUNNEL SOUTH", "downtown-south"), ("THE COURTHOUSE ROOF", "courthouse"))
EXIT_AT = (0.35, 0.55, 0.75, 0.90)  # fraction of the day each exit (in seeded order) opens at; the last one stays open until dark
HOLD_GAP = 3.0                     # two exit reports further apart than this restart the hold (the player walked off)
EXIT_HEAT = 2.0                    # heat per second a held exit adds to its district (the engine is running)

LIGHTS = ("noon", "afternoon", "dusk", "dark")
LIGHT_AT = (0.0, 0.30, 0.60, 0.85)
# per light: (cap base, cap per player, seconds between spawns, clicker every n-th, stalker every n-th (0 = none))
LIGHT_PACE = {"noon": (2, 0.5, 12.0, 0, 0), "afternoon": (3, 0.5, 8.0, 4, 0), "dusk": (4, 1.0, 5.0, 3, 0), "dark": (6, 1.0, 3.0, 3, 5)}
NOISE_HEAT = {1: 4.0, 2: 8.0, 3: 14.0}   # a shot / a burst / an explosion
HEAT_FADE = 0.5                    # heat lost per second
HOT_MIN = 6.0                      # below this no district is "hot" (the host spawns anywhere)
HORDE_HEAT = 40.0
HORDE_COOLDOWN = 90.0
FILTER_SECS = 60

TIERS = {1: (1, 0), 2: (2, 0), 3: (4, 1)}   # cache tier -> (supplies, filters)
TIER_WEIGHTS = ((1, 60), (2, 30), (3, 10))


def light_of(frac):
    out = LIGHTS[0]
    for name, at in zip(LIGHTS, LIGHT_AT):
        if frac >= at:
            out = name
    return out


def clock_text(frac):
    """The in-world time for a fraction of the day: 12:00 at the start, 21:00 at dark."""
    m = int(12 * 60 + max(0.0, min(1.0, frac)) * 9 * 60)
    return "%02d:%02d" % (m // 60, m % 60)


def crew_size(n):
    return 2 if n <= 6 else 3


def make_crews(players, faction_of=lambda tok: ""):
    """[[token, ...], ...]: crews of crew_size(n), the same side together where the numbers allow (stable: slot order within a side)."""
    n = len(players)
    size = crew_size(n)
    order = sorted(range(n), key=lambda i: (faction_of(players[i]) or "~", i))
    crews = [[players[i] for i in order[k:k + size]] for k in range(0, n, size)]
    if len(crews) > 1 and len(crews[-1]) == 1 and size == 3:
        crews[-2:] = [crews[-2][:2], crews[-2][2:] + crews[-1]]     # 3 + 1 -> 2 + 2: nobody goes in alone when a pair is possible
    return crews


def plan_caches(seed, n):
    """[tier, ...] of n caches from the match seed."""
    rng = random.Random(seed)
    tiers, weights = zip(*TIER_WEIGHTS)
    return [rng.choices(tiers, weights)[0] for _ in range(n)]


def exit_order(seed):
    rng = random.Random(seed ^ 0x5EA771E)
    order = list(range(len(EXITS)))
    rng.shuffle(order)
    return order


class Expedition:
    def __init__(self, day_secs=None, first_secs=None, extract_secs=None, exit_window=None, caches=None, pack_max=None, cap_max=None,
                 kinds=None, now=time.time, log=print, keep=30.0, seed=None):
        env = os.environ
        g = lambda v, k, d: v if v is not None else env.get(k, d)          # noqa: E731
        self.day_secs = float(g(day_secs, "T2R_EXP_DAY_SECS", "1080"))
        self.first_secs = float(g(first_secs, "T2R_EXP_FIRST_SECS", "20"))
        self.extract_secs = float(g(extract_secs, "T2R_EXP_EXTRACT_SECS", "20"))
        self.exit_window = float(g(exit_window, "T2R_EXP_EXIT_WINDOW", "150"))
        self.n_caches = int(g(caches, "T2R_EXP_CACHES", "40"))
        self.pack_max = int(g(pack_max, "T2R_EXP_PACK_MAX", "8"))
        self.cap_max = int(g(cap_max, "T2R_EXP_CAP_MAX", "16"))
        ks = kinds if kinds is not None else env.get("T2R_INF_KINDS", "runner,clicker")
        self.kinds = {k.strip() for k in ks.split(",") if k.strip() in KINDS} or {"runner"}
        self.now = now
        self.log = log
        self.keep = keep
        self.seed = seed                     # None = a new random seed per match (tests pin it)
        self.lock = threading.Lock()
        self.matches = {}
        self.by_token = {}
        self.results = {}                    # (mid, token) -> banked, kept after the record goes (the clan day is booked after the match)

    # ------------------------------------------------------------ match lifecycle
    def start(self, mid, players, team_of=None, mode=None, faction_of=lambda tok: ""):
        with self.lock:
            self._drop(mid)
            if mode != MODE:
                return mode
            t = self.now()
            seed = self.seed if self.seed is not None else random.getrandbits(32)
            crews = make_crews(list(players), faction_of)
            tiers = plan_caches(seed, self.n_caches)
            r = {"players": list(players), "crews": crews, "crew": {p: k for k, c in enumerate(crews) for p in c}, "t0": t,
                 "seed": seed, "tiers": tiers, "cache": [TIERS[x][0] for x in tiers], "cfilt": [TIERS[x][1] for x in tiers],
                 "exits": exit_order(seed), "hold": {}, "heat": [0.0] * len(DISTRICTS), "heat_at": t, "horde_at": -1e9, "horde_left": 0,
                 "st": {p: {"state": "in", "pack": 0, "filters": 0, "banked": 0, "drop": None} for p in players},
                 "drops": {}, "next_drop": DROP_BASE, "alive": {}, "next_id": 1, "kills": 0, "last_spawn": -1e9,
                 "seen": {}, "result": "", "ended": None, "seq": {}}
            self.matches[mid] = r
            for p in players:
                self.by_token[p] = mid
        self.log("EXPEDITION start", mid, "players", len(players), "crews", [len(c) for c in crews], "seed", seed)
        return mode

    def roster(self, mid, players, team_of=None):
        """A joiner before the drop-in joins the smallest crew; once the day runs, a joiner only watches (state 'late')."""
        with self.lock:
            r = self.matches.get(mid)
            if not r:
                return
            for p in players:
                if p in r["st"]:
                    continue
                if self._phase(r) == "pre":
                    if not r["crews"] or min(len(c) for c in r["crews"]) >= crew_size(len(r["st"]) + 1):
                        r["crews"].append([])                  # every crew full: the joiner starts a new one
                    k = min(range(len(r["crews"])), key=lambda i: len(r["crews"][i]))
                    r["crews"][k].append(p)
                    r["crew"][p] = k
                    r["st"][p] = {"state": "in", "pack": 0, "filters": 0, "banked": 0, "drop": None}
                else:
                    r["st"][p] = {"state": "late", "pack": 0, "filters": 0, "banked": 0, "drop": None}
                self.by_token[p] = mid
            r["players"] = list(players)

    def end(self, mid, winner=None):
        with self.lock:
            r = self.matches.get(mid)
            if r and r["ended"] is None:
                self._settle(r, "ended")
                r["ended"] = self.now()
                self.log("EXPEDITION end", mid, "board", self._board(r))

    def drop(self, mid):
        with self.lock:
            self._drop(mid)

    def banked(self, mid, token):
        """Supplies `token` carried out of match `mid` (None = not an Expedition match / unknown player): the clan's bottles for the day."""
        with self.lock:
            r = self.matches.get(mid)
            if r and token in r["st"]:
                return r["st"][token]["banked"]
            return self.results.get((mid, token))

    def _drop(self, mid):
        r = self.matches.pop(mid, None)
        if r:
            for p in r["st"]:
                if self.by_token.get(p) == mid:
                    self.by_token.pop(p, None)

    def _rec(self, token):
        mid = self.by_token.get(token)
        r = self.matches.get(mid) if mid is not None else None
        if r and r["ended"] is not None and self.now() - r["ended"] > self.keep:
            self._drop(mid)
            return None
        return r

    # ------------------------------------------------------------ the day
    def _day0(self, r):
        return r["t0"] + self.first_secs

    def _frac(self, r):
        return max(0.0, min(1.0, (self.now() - self._day0(r)) / self.day_secs))

    def _phase(self, r):
        if r["ended"] is not None or r["result"]:
            return "over"
        return "pre" if self.now() < self._day0(r) else "day"

    def _exit_window(self, r, k):
        """(opens, closes) of the k-th exit to open (absolute times); the last one closes at dark."""
        d0 = self._day0(r)
        opens = d0 + EXIT_AT[k] * self.day_secs
        closes = d0 + self.day_secs if k == len(EXIT_AT) - 1 else min(d0 + self.day_secs, opens + self.exit_window)
        return opens, closes

    def exit_states(self, r):
        """Per exit index (EXITS order): 0 not yet, 1 open, 2 closed."""
        now = self.now()
        out = [0] * len(EXITS)
        for k, e in enumerate(r["exits"]):
            o, c = self._exit_window(r, k)
            out[e] = 0 if now < o else 1 if now < c else 2
        return out

    # ------------------------------------------------------------ presence
    def present(self, r, p):
        seen = max(r["seen"].get(p, 0.0), r["t0"] + self.first_secs)
        return self.now() - seen < PRESENT_SECS

    def inside(self, r):
        return [p for p, s in r["st"].items() if s["state"] == "in"]

    # ------------------------------------------------------------ infected budget
    def _fade(self, r):
        now = self.now()
        dt = max(0.0, now - r["heat_at"])
        r["heat_at"] = now
        if dt:
            r["heat"] = [max(0.0, h - HEAT_FADE * dt) for h in r["heat"]]

    def hot(self, r):
        h = max(range(len(DISTRICTS)), key=lambda i: r["heat"][i])
        return h if r["heat"][h] >= HOT_MIN else -1

    def cap(self, r):
        base, per, _gap, _c, _s = LIGHT_PACE[light_of(self._frac(r))]
        n = max(1, len([p for p in self.inside(r) if self.present(r, p)]))
        return min(self.cap_max, int(base + per * n))

    def want(self, r):
        out = [0] * len(KINDS)
        if self._phase(r) != "day":
            return out
        room = self.cap(r) - len(r["alive"])
        if r["horde_left"] > 0:                                     # a horde may go 4 over the cap
            n = min(r["horde_left"], room + 4)
            if n > 0:
                out[0] = n
            return infected.fold(out, self.kinds)
        if room <= 0:
            return out
        _b, _p, gap, every_c, every_s = LIGHT_PACE[light_of(self._frac(r))]
        if self.now() - r["last_spawn"] < gap:
            return out
        k = r["next_id"]
        pick = 2 if every_s and k % every_s == 0 else 1 if every_c and k % every_c == 0 else 0
        out[pick] = 1
        return infected.fold(out, self.kinds)

    # ------------------------------------------------------------ rules
    def tick(self, r):
        if r["ended"] is not None or r["result"]:
            return
        self._fade(r)
        if self._phase(r) == "pre":
            return
        now = self.now()
        h = self.hot(r)
        if h >= 0 and r["heat"][h] >= HORDE_HEAT and now - r["horde_at"] >= HORDE_COOLDOWN:
            r["horde_at"] = now
            r["horde_left"] = 4 + len(self.inside(r)) // 2
            self.log("EXPEDITION horde in", DISTRICTS[h], "size", r["horde_left"])
        for p, s in r["st"].items():                               # gone players (left / crashed) are out; their packs go with them
            if s["state"] == "in" and now - max(r["seen"].get(p, 0.0), self._day0(r)) > GONE_SECS:
                s["state"] = "gone"
                s["pack"] = 0
        if self._frac(r) >= 1.0:
            self._settle(r, "dark")
        elif not self.inside(r):
            self._settle(r, "nobody left")

    def _settle(self, r, why):
        if r["result"]:
            return
        for s in r["st"].values():
            if s["state"] == "in":
                s["state"] = "lost"                                # still in the city at dark: the pack is lost with them
                s["pack"] = 0
        r["result"] = "over"
        mid = next((m for m, x in self.matches.items() if x is r), None)
        if mid is not None:
            for p, s in r["st"].items():
                self.results[(mid, p)] = s["banked"]
            while len(self.results) > 4000:
                self.results.pop(next(iter(self.results)))
        self.log("EXPEDITION over (%s)" % why, "board", self._board(r))

    def _board(self, r):
        """[(crew, banked, out, total)] best first."""
        rows = []
        for k, c in enumerate(r["crews"]):
            banked = sum(r["st"][p]["banked"] for p in c if p in r["st"])
            outn = sum(1 for p in c if p in r["st"] and r["st"][p]["state"] == "out")
            rows.append((k, banked, outn, len(c)))
        return sorted(rows, key=lambda x: (-x[1], -x[2], x[0]))

    def rank(self, r, k):
        board = self._board(r)
        for row in board:
            if row[0] == k:
                return 1 + sum(1 for o in board if (o[1], o[2]) > (row[1], row[2]))
        return 0

    def is_new(self, r, token, seq):
        if not seq:
            return True
        last = r["seq"].get(token)
        if last is not None and not (0 < ((seq - last) & 0xFFFF) < 0x8000):
            return False
        r["seq"][token] = seq
        return True

    def event(self, token, sub, seq=0, args=b""):
        with self.lock:
            r = self._rec(token)
            if r:
                r["seen"][token] = self.now()
                self.tick(r)
                if sub != SUB_POLL and not r["result"] and r["ended"] is None and self.is_new(r, token, seq):
                    self._apply(r, token, sub, args)
                    self.tick(r)
            return self._text(r, token)

    def _take(self, s, amount, filters):
        took = min(amount, self.pack_max - s["pack"])
        s["pack"] += took
        s["filters"] += filters
        return took

    def _apply(self, r, token, sub, args):
        s = r["st"].get(token)
        now = self.now()
        if sub in (SUB_SPAWNED, SUB_KILLED):                     # the infected ledger: any player in the match (the host spawns, anyone kills)
            if sub == SUB_SPAWNED and len(args) >= 3 and self._phase(r) == "day":
                kind, iid = args[0], int.from_bytes(args[1:3], "little")
                if kind < len(KINDS) and KINDS[kind] in self.kinds and iid >= 1 and iid not in r["alive"]:
                    r["alive"][iid] = kind
                    r["next_id"] = max(r["next_id"], iid + 1) & 0xFFFF or 1
                    r["last_spawn"] = now
                    if r["horde_left"] > 0:
                        r["horde_left"] -= 1
            elif sub == SUB_KILLED and len(args) >= 2:
                if r["alive"].pop(int.from_bytes(args[0:2], "little"), None) is not None:
                    r["kills"] += 1
            return
        if sub == SUB_NOISE and len(args) >= 2:                   # noise counts from anyone still in the city, also in the drop-in
            if s and s["state"] == "in" and args[0] < len(DISTRICTS):
                self._fade(r)
                r["heat"][args[0]] += NOISE_HEAT.get(max(1, min(3, args[1])), 4.0)
            return
        if not s or s["state"] != "in" or self._phase(r) != "day":
            return
        if sub == SUB_DIED:
            s["state"] = "dead"
            if s["pack"] or s["filters"]:
                did = r["next_drop"]
                r["next_drop"] += 1
                r["drops"][did] = [s["pack"], s["filters"]]
                s["drop"] = (did, s["pack"])
            s["pack"] = s["filters"] = 0
        elif sub == SUB_LOOT and len(args) >= 2:
            iid = int.from_bytes(args[0:2], "little")
            if iid < DROP_BASE:
                if iid < len(r["cache"]) and (r["cache"][iid] or r["cfilt"][iid]):
                    took = self._take(s, r["cache"][iid], r["cfilt"][iid])
                    r["cache"][iid] -= took
                    r["cfilt"][iid] = 0
            elif iid in r["drops"]:
                d = r["drops"][iid]
                took = self._take(s, d[0], d[1])
                d[0] -= took
                d[1] = 0
                if not d[0]:
                    del r["drops"][iid]
        elif sub == SUB_AT_EXIT and args:
            e = args[0]
            if e >= len(EXITS) or self.exit_states(r)[e] != 1:
                r["hold"].pop(token, None)
                return
            h = r["hold"].get(token)
            if h and h[0] == e and now - h[2] <= HOLD_GAP:
                h[1] += now - h[2]
                h[2] = now
            else:
                h = r["hold"][token] = [e, 0.0, now]
            self._fade(r)
            r["heat"][DISTRICTS.index(EXITS[e][1])] += EXIT_HEAT * HOLD_GAP / 2
            if h[1] >= self.extract_secs:
                s["state"] = "out"
                s["banked"] += s["pack"]
                s["pack"] = 0
                r["hold"].pop(token, None)
                self.log("EXPEDITION out:", token[:8], "via", EXITS[e][0], "banked", s["banked"])
        elif sub == SUB_FILTER:
            if s["filters"] > 0:
                s["filters"] -= 1

    def _text(self, r, token):
        if not r:
            return "on=0"
        s = r["st"].get(token) or {"state": "none", "pack": 0, "filters": 0, "banked": 0, "drop": None}
        now = self.now()
        frac = self._frac(r)
        phase = self._phase(r)
        ex = self.exit_states(r)
        nexit = closes = 0
        for k, e in enumerate(r["exits"]):
            o, c = self._exit_window(r, k)
            if ex[e] == 0 and not nexit:
                nexit = max(0, int(o - now))
            if ex[e] == 1:
                closes = max(closes, int(c - now))
        h = r["hold"].get(token)
        holding = h[1] if h and now - h[2] <= HOLD_GAP else 0.0
        k = r["crew"].get(token, -1)
        sq = "".join(str(r["crew"].get(p, -1)) if r["crew"].get(p, -1) >= 0 else "-" for p in r["players"])
        hot = self.hot(r)
        f = {"on": 1, "mode": MODE, "phase": phase, "light": light_of(frac) if phase == "day" else "-",
             "time": clock_text(frac), "left": max(0, int(self._day0(r) + self.day_secs - now)) if phase != "over" else 0,
             "drop_in": max(0, int(self._day0(r) - now)) if phase == "pre" else 0,
             "me": s["state"], "pack": s["pack"], "packmax": self.pack_max, "filters": s["filters"], "fsecs": FILTER_SECS, "banked": s["banked"],
             "mydrop": "%d:%d" % s["drop"] if s["drop"] else "-",
             "drops": ",".join("%d:%d" % (i, d[0]) for i, d in sorted(r["drops"].items())) or "-",
             "exits": "".join(str(x) for x in ex), "nexit": nexit, "closes": closes,
             "hold": int(holding), "extract": int(self.extract_secs),
             "cache": "".join(str(min(9, c)) for c in r["cache"]), "ctier": "".join(str(t) for t in r["tiers"]),
             "sq": sq, "mysq": k, "rank": self.rank(r, k) if k >= 0 else 0,
             "board": ",".join("%d:%d:%d:%d" % row for row in self._board(r)),
             "inside": len(self.inside(r)),
             "alive": len(r["alive"]), "cap": self.cap(r), "want": ",".join(str(n) for n in self.want(r)), "nid": r["next_id"],
             "hot": hot, "horde": int(r["horde_left"] > 0), "kills": r["kills"], "seed": r["seed"],
             "result": r["result"] or "-", "ended": int(r["ended"] is not None), "seq": r["seq"].get(token, 0)}
        return " ".join("%s=%s" % kv for kv in f.items())

    def parse_request(self, pl):
        if len(pl) < 65:
            return None
        token = pl[:64].decode("latin1", "ignore")
        if not all(ch in "0123456789abcdefABCDEF" for ch in token):
            return None
        sub = pl[64]
        seq = int.from_bytes(pl[65:67], "little") if len(pl) >= 67 else 0
        return token, sub, seq, pl[67:]
