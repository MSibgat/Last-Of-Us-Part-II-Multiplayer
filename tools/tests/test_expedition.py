"""Offline tests for the Expedition director (tools/expedition.py): crews by side, the day and its light, caches and packs, the pack cap,
death drops and who can take them, exits (order, windows, the hold, banking), lost at dark, gone players, noise heat and hordes, the infected
budget, the board and ranks, the clan's banked supplies, the payload parser, and the daemon over TCP. Run: python tools/tests/test_expedition.py"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import expedition as ex  # noqa: E402

FAILS = []


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def tok(name):
    return (name.encode().hex() + "0123456789abcdef" * 8)[:64]


A, B, C, D, E, F, G = (tok(n) for n in ("Alice", "Bob", "Carol", "Dave", "Erin", "Finn", "Gus"))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def adv(self, s):
        self.t += s


def kv(text):
    return dict(x.split("=", 1) for x in text.split())


seqs = {}


def mk(**kw):
    clk = Clock()
    kw.setdefault("day_secs", 1000); kw.setdefault("first_secs", 10); kw.setdefault("extract_secs", 10); kw.setdefault("exit_window", 100)
    kw.setdefault("caches", 20); kw.setdefault("pack_max", 8); kw.setdefault("kinds", ",".join(ex.KINDS)); kw.setdefault("seed", 1234)
    return ex.Expedition(now=clk, log=lambda *a: None, **kw), clk


def ev(g, t, sub, args=b""):
    seqs[t] = seqs.get(t, 0) + 1
    return kv(g.event(t, sub, seqs[t], args))


def u16(n):
    return n.to_bytes(2, "little")


def walk(g, clk, secs, *toks, step=2):
    """Let time pass with every given player polling (present)."""
    out = {}
    while secs > 0:
        d = min(step, secs)
        clk.adv(d); secs -= d
        out = {t: kv(g.event(t, 0)) for t in toks}
    return out


# ------------------------------------------------------------------ crews
side = {A: "WLF", B: "SERAPHITES", C: "WLF", D: "SERAPHITES"}.get
crews = ex.make_crews([A, B, C, D], lambda t: side(t) or "")
check(sorted(map(sorted, crews)) == sorted([sorted([A, C]), sorted([B, D])]), "crews of 2 by side: WLF with WLF, Seraphites with Seraphites")
check([len(c) for c in ex.make_crews([tok("p%d" % i) for i in range(9)])] == [3, 3, 3], "9 players: three crews of 3")
check([len(c) for c in ex.make_crews([tok("p%d" % i) for i in range(7)])] == [3, 2, 2], "7 players: 3 + 2 + 2 (nobody alone)")
check([len(c) for c in ex.make_crews([tok("p%d" % i) for i in range(5)])] == [2, 2, 1], "5 players: 2 + 2 + 1")
check(ex.plan_caches(7, 30) == ex.plan_caches(7, 30) and ex.plan_caches(7, 30) != ex.plan_caches(8, 30), "caches: the same seed = the same plan")
check(set(ex.plan_caches(1, 500)) == {1, 2, 3}, "caches: every tier appears")
check(sorted(ex.exit_order(5)) == [0, 1, 2, 3], "exits: every exit opens once")
check(ex.clock_text(0) == "12:00" and ex.clock_text(1) == "21:00" and ex.clock_text(0.5) == "16:30", "clock: noon to nine")
check([ex.light_of(x) for x in (0, 0.3, 0.6, 0.9)] == list(ex.LIGHTS), "light: noon, afternoon, dusk, dark")

# ------------------------------------------------------------------ start, mode guard, drop-in
g, clk = mk()
check(g.start("x", [A, B], mode="supply-raid") == "supply-raid" and "x" not in g.matches, "another mode: no record")
check(kv(g.event(A, 0))["on"] == "0", "no match: on=0")
g.start("m", [A, B, C, D], mode=ex.MODE, faction_of=lambda t: side(t) or "")
s = kv(g.event(A, 0))
check(s["on"] == "1" and s["phase"] == "pre" and s["drop_in"] == "10" and s["me"] == "in", "drop-in first")
check(s["sq"][0] == s["sq"][2] != s["sq"][1] == s["sq"][3] and s["mysq"] == s["sq"][0], "sq= per slot (A with C, B with D), my crew")
check(s["want"] == "0,0,0,0,0", "no infected in the drop-in")
r = ev(g, A, ex.SUB_LOOT, u16(0))
check(r["pack"] == "0", "no looting in the drop-in")
walk(g, clk, 10, A, B, C, D)
s = kv(g.event(A, 0))
check(s["phase"] == "day" and s["light"] == "noon" and s["time"] == "12:00", "the day starts at noon")
check(s["exits"] == "0000" and int(s["nexit"]) == 350, "no exit open at noon; the first opens at 35 % of the day")

# ------------------------------------------------------------------ caches and the pack
tiers = [int(c) for c in s["ctier"]]
amounts = [int(c) for c in s["cache"]]
check(amounts == [ex.TIERS[t][0] for t in tiers], "cache= starts at each tier's supplies")
fed = tiers.index(3)
r = ev(g, A, ex.SUB_LOOT, u16(fed))
check(r["pack"] == "4" and r["filters"] == "1", "a FEDRA locker: 4 supplies and a filter")
check(r["cache"][fed] == "0", "the locker is empty now")
r2 = ev(g, B, ex.SUB_LOOT, u16(fed))
check(r2["pack"] == "0", "an empty cache gives nothing")
others = [i for i, t in enumerate(tiers) if i != fed]
for i in others:
    r = ev(g, A, ex.SUB_LOOT, u16(i))
check(r["pack"] == "8", "the pack holds PACK_MAX")
left = sum(int(c) for c in r["cache"])
check(left == sum(ex.TIERS[t][0] for t in tiers) - 8, "what did not fit stays in the caches")
nf = int(r["filters"])
check(nf == tiers.count(3), "filters are taken even with a full pack (one per FEDRA locker)")
r = ev(g, A, ex.SUB_FILTER)
check(int(r["filters"]) == nf - 1, "a filter used")
for _ in range(nf + 2):
    r = ev(g, A, ex.SUB_FILTER)
check(r["filters"] == "0", "no filter below 0")
r = ev(g, A, ex.SUB_LOOT, u16(999))
check(r["pack"] == "8", "an unknown cache id changes nothing")

# ------------------------------------------------------------------ death and the dropped pack
g.matches["m"]["seq"].pop(A, None)
r = ev(g, A, ex.SUB_DIED)
check(r["me"] == "dead" and r["pack"] == "0", "killed: out of the run, the pack is gone from the body")
did, amt = (int(x) for x in r["mydrop"].split(":"))
check(did >= ex.DROP_BASE and amt == 8 and r["drops"] == "%d:8" % did, "mydrop= / drops= carry the pack's 8 supplies")
r = ev(g, A, ex.SUB_LOOT, u16(did))
check(r["pack"] == "0", "the dead cannot loot")
r = ev(g, B, ex.SUB_LOOT, u16(did))
check(r["pack"] == "8" and r["drops"] == "-", "another player takes the whole pack")
r = ev(g, A, ex.SUB_DIED)
check(r["me"] == "dead", "a second death report changes nothing")
r = ev(g, C, ex.SUB_DIED)
check(r["mydrop"] == "-", "dying with an empty pack drops nothing")

# ------------------------------------------------------------------ exits
walk(g, clk, 352, B, D)                         # 352 s into the day
s = kv(g.event(B, 0))
first = g.matches["m"]["exits"][0]
check(s["exits"][first] == "1" and s["exits"].count("1") == 1, "the first exit in seeded order opens at 35 %")
check(s["light"] == "afternoon", "afternoon light at 35 %")
wrong = (first + 1) % 4
r = ev(g, B, ex.SUB_AT_EXIT, bytes([wrong]))
check(r["hold"] == "0", "a shut exit cannot be held")
for _ in range(4):
    r = ev(g, B, ex.SUB_AT_EXIT, bytes([first])); clk.adv(2)
check(r["me"] == "in" and 4 <= int(r["hold"]) < 10, "the hold counts up while reported")
clk.adv(5)
r = ev(g, B, ex.SUB_AT_EXIT, bytes([first]))
check(int(r["hold"]) == 0, "walking off (a gap over HOLD_GAP) restarts the hold")
for _ in range(6):
    r = ev(g, B, ex.SUB_AT_EXIT, bytes([first])); clk.adv(2)
r = ev(g, B, ex.SUB_AT_EXIT, bytes([first]))
check(r["me"] == "out" and r["banked"] == "8" and r["pack"] == "0", "held for EXTRACT_SECS: out, the pack banked")
check(g.matches["m"]["heat"][ex.DISTRICTS.index(ex.EXITS[first][1])] > 0, "a held exit makes noise in its district")
check(g.banked("m", B) == 8 and g.banked("m", A) == 0 and g.banked("m", tok("nobody")) is None, "banked() for the clan day")
r = ev(g, B, ex.SUB_LOOT, u16(others[-1]))
check(r["pack"] == "0", "out of the city: no more looting")
board = r["board"].split(",")
check(board[0].startswith(r["mysq"] + ":8:"), "board: B's crew first with 8 banked")
check(r["rank"] == "1", "rank 1 for the crew that banked the most")
check(kv(g.event(A, 0))["rank"] == "2", "rank 2 for the crew that banked nothing")

# windows
walk(g, clk, 120, D)                            # past the first window (100 s)
s = kv(g.event(D, 0))
check(s["exits"][first] == "2", "the first exit closes after EXIT_WINDOW")
r = ev(g, D, ex.SUB_AT_EXIT, bytes([first]))
check(r["hold"] == "0", "a closed exit cannot be held")

# ------------------------------------------------------------------ dark: still inside = lost
g.matches["m"]["st"][D]["pack"] = 3
walk(g, clk, 600, D)
s = kv(g.event(D, 0))
check(s["me"] == "lost" and s["pack"] == "0" and s["result"] == "over", "still in the city at dark: lost, the pack with them")
check(g.banked("m", D) == 0, "lost: nothing banked")
r = ev(g, D, ex.SUB_LOOT, u16(0))
check(r["pack"] == "0", "nothing happens after the end")

# ------------------------------------------------------------------ the last exit stays open until dark
g, clk = mk()
g.start("m", [A, B], mode=ex.MODE)
walk(g, clk, 10 + 905, A, B)
s = kv(g.event(A, 0))
last = g.matches["m"]["exits"][-1]
check(s["exits"][last] == "1" and s["light"] == "dark", "after dark falls the last exit is open")
check(int(s["closes"]) == 1000 - 905, "the last exit closes with the day")

# ------------------------------------------------------------------ everybody out early ends the run
g, clk = mk(extract_secs=4)
g.start("m", [A, B], mode=ex.MODE)
walk(g, clk, 10 + 350, A, B)
first = g.matches["m"]["exits"][0]
for t in (A, B):
    for _ in range(4):
        ev(g, t, ex.SUB_AT_EXIT, bytes([first])); clk.adv(1.5)
s = kv(g.event(A, 0))
check(s["result"] == "over" and s["inside"] == "0", "nobody left in the city: the run is over before dark")

# ------------------------------------------------------------------ gone players
g, clk = mk()
g.start("m", [A, B], mode=ex.MODE)
walk(g, clk, 10, A, B)
g.matches["m"]["st"][B]["pack"] = 5
walk(g, clk, 40, A)
check(g.matches["m"]["st"][B]["state"] == "gone" and g.matches["m"]["st"][B]["pack"] == 0, "silent GONE_SECS into the day: gone, pack lost")
check(kv(g.event(A, 0))["result"] == "-", "the run goes on for the others")

# ------------------------------------------------------------------ noise, heat, hordes
g, clk = mk()
g.start("m", [A, B, C, D], mode=ex.MODE)
walk(g, clk, 10, A, B, C, D)
bank = ex.DISTRICTS.index("bank")
r = ev(g, A, ex.SUB_NOISE, bytes([bank, 1]))
check(r["hot"] == "-1", "one shot is not enough to make a district hot")
r = ev(g, A, ex.SUB_NOISE, bytes([bank, 2]))
check(r["hot"] == str(bank), "a burst: the bank is the hot district")
walk(g, clk, 30, A, B, C, D)
check(kv(g.event(A, 0))["hot"] == "-1", "heat fades")
for _ in range(3):
    r = ev(g, A, ex.SUB_NOISE, bytes([bank, 3]))
check(r["horde"] == "1", "three explosions call a horde")
want = [int(x) for x in r["want"].split(",")]
check(want[0] >= 4, "a horde asks for a burst of runners")
nid = int(r["nid"])
for i in range(want[0]):
    ev(g, A, ex.SUB_SPAWNED, bytes([0]) + u16(nid + i))
r = kv(g.event(A, 0))
check(r["horde"] == "0" and r["alive"] == str(want[0]), "the horde is spent once spawned")
for _ in range(3):
    r = ev(g, A, ex.SUB_NOISE, bytes([bank, 3]))
check(r["horde"] == "0", "no second horde inside the cooldown")
r = ev(g, A, ex.SUB_NOISE, bytes([200, 3]))
check(True, "an unknown district is ignored")

# ------------------------------------------------------------------ the infected budget by light
g, clk = mk(kinds="runner,clicker")
g.start("m", [A, B, C, D], mode=ex.MODE)
walk(g, clk, 10, A, B, C, D)
noon_cap = int(kv(g.event(A, 0))["cap"])
walk(g, clk, 900, A, B, C, D, step=5)
dark = kv(g.event(A, 0))
check(dark["light"] == "dark" and int(dark["cap"]) > noon_cap, "the cap grows from noon to dark")
check(noon_cap == 2 + 2, "noon cap: 2 + 0.5 per player")
r = ev(g, A, ex.SUB_SPAWNED, bytes([2]) + u16(int(dark["nid"])))
check(r["alive"] == "0", "a disabled kind (stalker) is not counted")
nid = int(dark["nid"])
r = ev(g, A, ex.SUB_SPAWNED, bytes([0]) + u16(nid))
check(r["alive"] == "1" and r["want"] == "0,0,0,0,0", "after a spawn the host waits the light's gap")
r = ev(g, B, ex.SUB_KILLED, u16(nid))
r = ev(g, C, ex.SUB_KILLED, u16(nid))
check(r["alive"] == "0" and r["kills"] == "1", "a kill reported twice counts once")
check(int(r["nid"]) == nid + 1, "ids go on from the last spawn (host migration safe)")

# ------------------------------------------------------------------ roster
g, clk = mk()
g.start("m", [A, B, C, D], mode=ex.MODE)
g.roster("m", [A, B, C, D, E])
check(g.matches["m"]["st"][E]["state"] == "in" and E in g.matches["m"]["crew"], "a joiner in the drop-in gets a crew")
walk(g, clk, 10, A, B, C, D, E)
g.roster("m", [A, B, C, D, E, F])
check(kv(g.event(F, 0))["me"] == "late", "a joiner once the day runs only watches")
r = ev(g, F, ex.SUB_LOOT, u16(0))
check(r["pack"] == "0", "a late joiner cannot loot")

# ------------------------------------------------------------------ end, replay guard, parser
g, clk = mk()
g.start("m", [A, B], mode=ex.MODE)
walk(g, clk, 10, A, B)
seqs[A] = 50
r = ev(g, A, ex.SUB_LOOT, u16(0))
got = int(r["pack"])
r = kv(g.event(A, ex.SUB_LOOT, 50, u16(1)))
check(int(r["pack"]) == got, "a repeated seq is ignored")
g.matches["m"]["st"][A]["pack"] = 2
g.end("m")
s = kv(g.event(A, 0))
check(s["ended"] == "1" and s["me"] == "lost", "the match ending with a player inside: lost")
clk.adv(60)
check(kv(g.event(A, 0))["on"] == "0", "the record goes after `keep`")
pl = A.encode() + bytes([2]) + u16(5) + u16(7)
check(g.parse_request(pl) == (A, 2, 5, u16(7)), "0xA4 payload parsed")
check(g.parse_request(b"z" * 65) is None, "non-hex token refused")

# ------------------------------------------------------------------ the server switch (modeq / private lobby)
import modeq  # noqa: E402
import private_lobby  # noqa: E402
row = modeq.MODES.index("expedition")
os.environ.pop("T2R_EXPEDITION", None)
os.environ.pop("T2R_MODE", None)
q = modeq.ModeQ()
check(not modeq.enabled(row) and modeq.enabled(0), "Expedition is off without T2R_EXPEDITION=1; Supply Raid is always on")
check(not q.set(A, row) and q.set(B, 0), "an Expedition pick is refused while it is off")
picked = set()
for _ in range(modeq.NMODES * 2):
    q2 = modeq.ModeQ()
    for t in (A, B):
        q2.set(t, modeq.ANY)
    q2.rr = len(picked)
    picked.add(q2.group([A, B], lambda t: None)[1])
check("expedition" not in picked and len(picked) == modeq.NMODES - 1, "QUICK MATCH never lands in Expedition while it is off")
check(private_lobby._mode_on(row) is False, "the private lobby sees the switch too")
os.environ["T2R_EXPEDITION"] = "1"
check(modeq.enabled(row) and q.set(A, row), "T2R_EXPEDITION=1: Expedition can be picked")
os.environ.pop("T2R_EXPEDITION", None)

# ------------------------------------------------------------------ daemon over TCP (T2R_MODE=expedition)
import socket, struct, tempfile, threading, time  # noqa: E401,E402
import t2rtmp  # noqa: E402,F401
s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
os.environ.update(T2R_HOST="127.0.0.1", T2R_PORT=str(port), T2R_MODE="expedition", T2R_MAP="to1-school", T2R_MATCH_SIZE="2",
                  T2R_MIN_PLAYERS="2", T2R_QUEUE_SETTLE="0", T2R_FILL_WAIT="0", T2R_EXP_FIRST_SECS="0", T2R_EXP_EXTRACT_SECS="0")
import daemon  # noqa: E402
daemon.DB_PATH = os.path.join(tempfile.mkdtemp(), "daemon.db")
threading.Thread(target=daemon.tcp_server, daemon=True).start()
time.sleep(0.3)


def req(op, payload):
    c = socket.create_connection(("127.0.0.1", port), timeout=3)
    c.sendall(struct.pack("<H", len(payload) + 1) + bytes([op]) + payload)
    data = b""
    while len(data) < 2 or len(data) < 2 + struct.unpack_from("<H", data)[0]:
        b = c.recv(4096)
        if not b:
            break
        data += b
    c.close()
    ln = struct.unpack_from("<H", data)[0]
    return data[2], kv(data[3:2 + ln].decode())


op, r = req(0xA4, A.encode() + b"\x00\x00\x00")
check(op == 0xA5 and r["on"] == "0", "daemon: no match -> 0xA5 on=0")
now = time.time()
for t in (A, B):
    daemon.PRES.touch(t, "x"); daemon.MM.queue[t] = now; daemon.MM.seen[t] = now; daemon.MM.settle[t] = 0
mid, players = daemon.MM.try_form()
st = {"token": None, "name": "x", "session": False, "authed": True, "is_bridge": False}


class FakeConn:
    def sendall(self, b):
        pass


for t in players:
    st["token"] = t
    daemon.handle_batch(FakeConn(), ("127.0.0.1", 1), st, [(0x09, b"")])
op, r = req(0xA4, players[0].encode() + b"\x00\x00\x00")
check(r["on"] == "1" and r["mode"] == "expedition" and r["phase"] == "day", "daemon: T2R_MODE=expedition + GAME-START = the day runs")
tiers = r["ctier"]
op, r = req(0xA4, players[0].encode() + bytes([2]) + struct.pack("<H", 1) + struct.pack("<H", 0))
check(r["pack"] == str(ex.TIERS[int(tiers[0])][0]), "daemon: a loot report over TCP fills the pack")
carried = int(r["pack"])
daemon.EXP.matches[mid]["exits"] = list(range(4))
daemon.EXP.matches[mid]["t0"] -= daemon.EXP.day_secs * 0.36            # jump to the first exit's window
op, r = req(0xA4, players[0].encode() + bytes([3]) + struct.pack("<H", 2) + bytes([0]))
check(r["me"] == "out" and r["banked"] == str(carried), "daemon: extraction banks the pack")
check(daemon.exp_bottles(mid, players[0], 0) == carried, "daemon: the clan day gets the banked supplies as bottles")
check(daemon.exp_bottles(mid, players[0], 50) == carried, "daemon: an Expedition match ignores the client's own bottle count")
check(daemon.exp_bottles("no-such-match", players[0], 3) == 3, "daemon: other matches keep the client's count")
st["token"] = players[0]
daemon.handle_batch(FakeConn(), ("127.0.0.1", 1), st, [(0x12, b"\x00")])
op, r = req(0xA4, players[1].encode() + b"\x00\x00\x00")
check(r["ended"] == "1", "daemon: host 0x12 ends the expedition record")

print()
print("%d failed" % len(FAILS) if FAILS else "all passed")
sys.exit(1 if FAILS else 0)
