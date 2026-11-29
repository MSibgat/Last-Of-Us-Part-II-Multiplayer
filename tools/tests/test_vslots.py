"""Offline tests for virtual slots (tools/vslots.py) and the large Expedition run that uses them: symmetric views of at most K - 1 others,
the nearest first, crewmates first and farther, hysteresis (no flapping), swaps only after the dwell and only when both ends gain, events
for the client, relay routing and rewriting (unicast, broadcast, out of view), gone players, a 100-player spread at the cap, and the large
run in tools/expedition.py (13 crews of 8 / 7, views and relay sids in the reply, district spawners, hordes by district, the relay hook).
Run: python tools/tests/test_vslots.py"""
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import vslots as vs  # noqa: E402
import expedition as ex  # noqa: E402

FAILS = []


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def adv(self, s):
        self.t += s


def symmetric(w):
    for a, links in w.links.items():
        for b in links:
            if a not in w.links.get(b, {}):
                return False
            if w.local_of(a, b) is None or w.local_of(b, a) is None:
                return False
    return True


def degrees_ok(w):
    return all(len(v) <= w.k - 1 for v in w.links.values()) and all(len(v) <= w.k - 1 for v in w.slots.values())


# ------------------------------------------------------------------ a small world
clk = Clock()
w = vs.World(k=6, now=clk)
for g, crew in (("a", 0), ("b", 0), ("c", 1), ("d", 1), ("e", 2)):
    w.join(g, crew, 100 + ord(g))
w.move("a", 0, 0); w.move("b", 250, 0); w.move("c", 10, 0); w.move("d", 20, 0); w.move("e", 30, 0)
w.update()
check(symmetric(w) and degrees_ok(w), "views are symmetric and hold at most K - 1 others")
check("b" in w.links["a"], "a crewmate 250 m away is in view (crew reach)")
check("b" not in w.links["c"], "a stranger 240 m away is not (view reach)")
check(sorted(w.view("a").values()) == ["a", "b", "c", "d", "e"] and w.view("a")[0] == "a", "local slot 0 is the player itself")
ev = w.take_events("a")
check(sorted(g for _s, g in ev) == ["b", "c", "d", "e"] and w.take_events("a") == [], "events tell the client who came into which slot, once")
w.leave("b"); w.leave("e"); w.take_events("a")
w.move("d", 20, 0)
# hysteresis
w.move("d", 140, 0)
w.update()
check("d" in w.links["a"], "a link lives on past VIEW_M (up to KEEP_M)")
w.move("d", 200, 0)
w.update()
check("d" not in w.links["a"], "past KEEP_M the link goes")
check(any(g is None for _s, g in w.take_events("a")), "an emptied slot is an event (None)")
# swaps: dwell and both-ends rule
clk2 = Clock()
w2 = vs.World(k=3, now=clk2)
for g in "pqrs":
    w2.join(g, ord(g), ord(g))
w2.move("p", 0, 0); w2.move("q", 100, 0); w2.move("r", 110, 0); w2.move("s", 300, 0)
w2.update()
check(set(w2.links["p"]) == {"q", "r"}, "two slots: the two nearest")
w2.move("s", 5, 0)
w2.update()
check("s" not in w2.links["p"], "no swap before DWELL_S")
clk2.adv(vs.DWELL_S + 1)
w2.update()
check("s" in w2.links["p"] and symmetric(w2) and degrees_ok(w2), "after the dwell a much closer player swaps out the farthest link")
# route
clk3 = Clock()
w3 = vs.World(k=4, now=clk3)
for k3, (g, sid) in enumerate((("x", 11), ("y", 22), ("z", 33), ("far", 44))):
    w3.join(g, k3, sid)
w3.move("x", 0, 0); w3.move("y", 5, 0); w3.move("z", 9, 0); w3.move("far", 900, 0)
w3.update()
ly = w3.local_of("x", "y")
pkt = bytes([2]) + (11).to_bytes(4, "little") + bytes([0, ly]) + b"T2RO\x01\x00\x05payload"
out = w3.route(pkt)
check(len(out) == 1 and out[0][0] == 22, "a packet to local slot d reaches the player in it")
bsid, rp = out[0]
check(rp[1:5] == (22).to_bytes(4, "little") and rp[5] == w3.local_of("y", "x") and rp[6] == 0 and rp[7:] == pkt[7:],
      "rewritten: the recipient's sid, the sender's slot in the recipient's view, dst 0, payload untouched")
bc = w3.route(bytes([2]) + (11).to_bytes(4, "little") + bytes([0, 0xFF]) + b"hi")
check(sorted(s for s, _p in bc) == [22, 33], "a broadcast reaches the sender's view only (not the far player)")
check(w3.route(bytes([2]) + (11).to_bytes(4, "little") + bytes([0, 3]) + b"x") == [], "an empty local slot goes nowhere")
check(w3.route(bytes([2]) + (99).to_bytes(4, "little") + bytes([0, 1]) + b"x") == [], "an unknown sid goes nowhere")
clk3.adv(vs.GONE_S + 1)
w3.move("x", 0, 0); w3.move("y", 5, 0)
w3.update()
check("z" not in w3.players and "z" not in w3.links["x"] and w3.local_of("x", "z") is None, "no position for GONE_S: out of the world")

# ------------------------------------------------------------------ 100 players
clk4 = Clock()
w4 = vs.World(now=clk4)
rng = random.Random(3)
crews = ex.make_crews(["p%03d" % i for i in range(100)])
crew_of = {p: k for k, c in enumerate(crews) for p in c}
for i, p in enumerate(crew_of):
    w4.join(p, crew_of[p], 1000 + i)
centres = [(rng.uniform(-600, 600), rng.uniform(-600, 600)) for _ in crews]
for p in crew_of:
    cx, cz = centres[crew_of[p]]
    w4.move(p, cx + rng.uniform(-30, 30), cz + rng.uniform(-30, 30))
w4.update()
check(symmetric(w4) and degrees_ok(w4), "100 players: symmetric views, never more than K - 1 = 15 others")
crewok = sum(1 for p in crew_of if w4.crew_links(p) == min(w4.crew_cap, sum(1 for o in crew_of if o != p and crew_of[o] == crew_of[p])))
check(crewok >= 95, "a grouped crew fills its crew slots, %d at most (%d / 100)" % (w4.crew_cap, crewok))
check(all(w4.crew_links(p) <= w4.crew_cap for p in crew_of), "never more than K - 1 - STRANGER_SLOTS crewmates in a view")
mk = w4.markers("p000")
check(len(mk) == sum(1 for o in crew_of if crew_of[o] == crew_of["p000"]) - 1 - w4.crew_links("p000"), "the rest of the crew are HUD markers")
# two crews meeting: the stranger slots let them see each other
clk6 = Clock()
w6 = vs.World(now=clk6)
for i in range(16):
    w6.join("m%d" % i, i // 8, i)
    w6.move("m%d" % i, (i // 8) * 40 + (i % 8), 0)
w6.update()
check(all(any(w6.players[o]["crew"] != w6.players["m%d" % i]["crew"] for o in w6.links["m%d" % i]) for i in range(16)),
      "two crews of 8 face to face: everybody sees at least one enemy")
links = sum(len(v) for v in w4.links.values()) // 2
check(links <= 100 * 15 // 2, "at most K - 1 streams per client (%d links, a full mesh would be 4950)" % links)
before = {p: dict(w4.slots[p]) for p in crew_of}
for _ in range(5):
    clk4.adv(0.25)
    for p in crew_of:
        x, z = w4.players[p]["pos"]
        w4.move(p, x + rng.uniform(-1, 1), z + rng.uniform(-1, 1))
    w4.update()
moved = sum(1 for p in crew_of if w4.slots[p] != before[p])
check(moved <= 5, "small moves do not reshuffle the slots (%d views changed)" % moved)

# ------------------------------------------------------------------ the large Expedition run
check([len(c) for c in ex.make_crews(["p%d" % i for i in range(100)])] == [8] * 9 + [7] * 4, "100 players: 13 crews (9 of 8, 4 of 7)")
check([len(c) for c in ex.make_crews(["p%d" % i for i in range(50)])] == [8] + [7] * 6, "50 players: 7 crews of 7-8")
check([len(c) for c in ex.make_crews(["p%d" % i for i in range(16)])] == [8, 8], "16 players: two crews of 8")
check(ex.crew_size(9) == 4 and ex.crew_size(64) == 8, "a small match splits smaller; 16+ players = crews of 8")


def tok(i):
    return ("%04x" % i) * 16


clk5 = Clock()
g = ex.Expedition(now=clk5, log=lambda *a: None, day_secs=1000, first_secs=5, caches=20, seed=9, kinds="runner,clicker")
P = [tok(i) for i in range(60)]
g.start("big", P, mode=ex.MODE)
r = g.matches["big"]
check(r["vs"] is not None and len(r["crews"]) == 8, "60 players: a large run with views, 8 crews")


def kvs(t):
    return dict(x.split("=", 1) for x in t.split())


def pos_args(d, x, z):
    return bytes([d]) + int(x * 10).to_bytes(2, "little", signed=True) + int(z * 10).to_bytes(2, "little", signed=True)


clk5.adv(6)
bank, hotel = ex.DISTRICTS.index("bank"), ex.DISTRICTS.index("hotel")
for i, p in enumerate(P):
    d = bank if i < 30 else hotel
    base = 0 if d == bank else 800
    g.event(p, 0, 0, pos_args(d, base + (i % 30) * 3, (r["crew"][p]) * 4))
s0 = kvs(g.event(P[0], 0, 0, pos_args(bank, 0, 0)))
check(s0["sq"] == "-" and s0["crews"] == "8", "large run: no sq= list, crews=")
view = [x.split(":") for x in s0["view"].split(",")]
check(view[0][0] == "0" and 2 <= len(view) <= 16, "view=: slot 0 is me, up to 15 others")
check(int(s0["sid"]) == ex.Expedition.sid_of("big", 0) and g.is_vs_sid(int(s0["sid"])), "sid= is the client's own relay session")
s30 = kvs(g.event(P[30], 0, 0, pos_args(hotel, 800, 0)))
check(s0["ihost"] == "1" and s30["ihost"] == "1", "each district has its own spawner (first player there)")
s1 = kvs(g.event(P[1], 0, 0, pos_args(bank, 3, 0)))
check(s1["ihost"] == "0" and s1["want"] == "0,0,0,0,0", "everybody else in the district spawns nothing")
check(int(s0["cap"]) == g.cap_max, "a crowded district hits its own cap")
nid = int(s0["nid"])
g.event(P[0], ex.SUB_SPAWNED, 1, bytes([0]) + nid.to_bytes(2, "little") + bytes([bank]))
s0 = kvs(g.event(P[0], 0, 0, pos_args(bank, 0, 0)))
s30 = kvs(g.event(P[30], 0, 0, pos_args(hotel, 800, 0)))
check(s0["alive"] == "1" and s30["alive"] == "0", "infected alive are counted per district")
for k in range(3):
    g.event(P[31], ex.SUB_NOISE, 1 + k, bytes([hotel, 3]))
s30 = kvs(g.event(P[30], 0, 0, pos_args(hotel, 800, 0)))
s0 = kvs(g.event(P[0], 0, 0, pos_args(bank, 0, 0)))
check(s30["hot"] == str(hotel) and int(s30["want"].split(",")[0]) >= 4, "a horde in the hotel goes to the hotel's spawner")
check(r["horde_left"].get(bank, 0) == 0, "... not to the bank's")
# relay hook
la = next(int(x[0]) for x in view if x[0] != "0")
pkt = bytes([2]) + ex.Expedition.sid_of("big", 0).to_bytes(4, "little") + bytes([0, la]) + b"T2RO"
routed = g.route(pkt)
check(routed and len(routed) == 1 and g.is_vs_sid(routed[0][0]), "route(): a packet of the large run goes to one view")
check(g.route(bytes([2]) + (12345).to_bytes(4, "little") + bytes([0, 1]) + b"x") is None, "route(): other sessions are not ours")
g.end("big"); clk5.adv(60); g.event(P[0], 0)
check(not g.is_vs_sid(ex.Expedition.sid_of("big", 0)), "the run's sessions go with its record")
# ------------------------------------------------------------------ stand-ins (the second tier)
import struct  # noqa: E402
clk7 = Clock()
w7 = vs.World(k=4, now=clk7)
for i in range(30):
    w7.join("s%d" % i, i, 500 + i)
    w7.players["s%d" % i]["pid"] = i
    w7.move("s%d" % i, i * 5.0, 0)
w7.update()
px = w7.proxies("s0")
check(px and all(o not in w7.links["s0"] for o in px), "stand-ins are the players in sight NOT in a full slot")
dd = [w7.players[o]["pos"][0] for o in px]
check(dd == sorted(dd), "stand-ins nearest first")
check(len(w7.proxies("s0", max_n=5)) == 5, "PROXY_MAX caps them")
w7.move("s29", 2000, 0)
check("s29" not in w7.proxies("s0"), "out of sight: no stand-in")
st = bytes([6]) + (500).to_bytes(4, "little") + struct.pack("<4f", 1.5, 2.0, 0.0, 3.14159) + bytes([7, 0])
g0, pk = w7.state(st)
check(g0 == "s0" and pk[0] == 7 and pk[1] == len(w7.proxies("s0")), "op 0x06 STATE moves the player and answers 0x07 with its stand-ins")
e0 = pk[2:12]
check(len(pk) == 2 + 10 * pk[1], "0x07: 10 bytes per stand-in")
pid0 = e0[0]
x0 = int.from_bytes(e0[1:3], "little", signed=True) / 10
check(w7.players[[o for o in w7.players if w7.players[o]["pid"] == pid0][0]]["pos"][0] == x0, "0x07 carries the stand-in's id and position")
check(w7.state(bytes([6]) + (9999).to_bytes(4, "little") + bytes(18)) is None, "an unknown sid gets no stand-ins")
check(w7.state(bytes([6]) + (500).to_bytes(4, "little") + struct.pack("<4f", float("nan"), 0, 0, 0) + bytes(2)) is None, "NaN state refused")
# hits on stand-ins, in the large run
g3c = Clock()
g3 = ex.Expedition(now=g3c, log=lambda *a: None, day_secs=1000, first_secs=1, seed=4)
Q = [tok(200 + i) for i in range(40)]
g3.start("h", Q, mode=ex.MODE)
g3c.adv(2)
for i, p in enumerate(Q):
    g3.event(p, 0, 0, pos_args(0, i * 6.0, 0))                     # a line: the far end is a stand-in for Q[0]
r3 = g3.matches["h"]
far = r3["vs"].proxies(Q[0])
check(bool(far), "the large run has stand-ins for a long line of players")
vpid = Q.index(far[0])
rr = kvs(g3.event(Q[0], ex.SUB_HIT, 1, bytes([vpid, 200, 1])))
hv = kvs(g3.event(far[0], 0, 0, pos_args(0, vpid * 6.0, 0)))
check(hv["hits"] == "0:%d:1" % ex.HIT_MAX, "a hit on a stand-in reaches its player (shooter no., damage capped, headshot)")
check(kvs(g3.event(far[0], 0))["hits"] == "-", "... once")
near = next(iter(r3["vs"].links[Q[0]]))
g3.event(Q[0], ex.SUB_HIT, 2, bytes([Q.index(near), 30]))
check(kvs(g3.event(near, 0))["hits"] == "-", "a full-slot player is hit through the game, not as a stand-in")
for k in range(20):
    g3.event(Q[0], ex.SUB_HIT, 3 + k, bytes([vpid, 10]))
check(len(kvs(g3.event(far[0], 0))["hits"].split(",")) == ex.HITS_PER_S - 1, "hits are rate limited per shooter")
stp = bytes([6]) + ex.Expedition.sid_of("h", 0).to_bytes(4, "little") + struct.pack("<4f", 0, 0, 0, 0) + bytes(2)
check(g3.state(stp)[0] == 7, "Expedition.state(): the relay's 0x06 hook answers with stand-ins")
check(g3.state(bytes([6]) + (1).to_bytes(4, "little") + bytes(18)) is None, "Expedition.state(): other sessions are not ours")
# host migration: 9..16 slots
import hostmig  # noqa: E402
fake = {"players": ["p%d" % i for i in range(12)], "gone": {3, 9}, "host": 0, "epoch": 1}
rep = hostmig.HostMigration._reply(type("H", (), {"_alive_mask": hostmig.HostMigration._alive_mask})(), fake, 0)
check(len(rep) == 6 and rep[3] == 0xF7 and rep[5] == 0x0D, "0xE7 of a 12-slot match: mask low byte + appended high byte (slots 3 and 9 gone)")
fake8 = {"players": ["p%d" % i for i in range(8)], "gone": set(), "host": 0, "epoch": 1}
check(len(hostmig.HostMigration._reply(type("H", (), {"_alive_mask": hostmig.HostMigration._alive_mask})(), fake8, 0)) == 5, "an 8-slot match keeps the old 5-byte reply")

g2 = ex.Expedition(now=Clock(), log=lambda *a: None, seed=1)
g2.start("small", P[:8], mode=ex.MODE)
check(g2.matches["small"]["vs"] is None, "8 players: a normal match, no views")

print()
print("%d failed" % len(FAILS) if FAILS else "all passed")
sys.exit(1 if FAILS else 0)
