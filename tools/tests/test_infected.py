"""Offline tests for the infected director (tools/infected.py): Holdout waves, quotas and the alive cap, spawn / kill bookkeeping, the
loss and the win, the break respawn rule, join in progress, Infested Raid pacing, ids that survive a host change, the payload parser,
and the daemon over TCP. Run: python tools/tests/test_infected.py"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import infected as inf  # noqa: E402

FAILS = []


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def tok(name):
    return (name.encode().hex() + "0123456789abcdef" * 8)[:64]


A, B, C, D, E = (tok(n) for n in ("Alice", "Bob", "Carol", "Dave", "Erin"))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def adv(self, s):
        self.t += s


def kv(text):
    return dict(x.split("=", 1) for x in text.split())


def mk(**kw):
    clk = Clock()
    kw.setdefault("waves", 2); kw.setdefault("break_secs", 10); kw.setdefault("first_secs", 5); kw.setdefault("kinds", ",".join(inf.KINDS))
    return inf.Infected(now=clk, log=lambda *a: None, **kw), clk


seqs = {}


def ev(g, t, sub, args=b""):
    seqs[t] = seqs.get(t, 0) + 1
    return kv(g.event(t, sub, seqs[t], args))


def polls(g, clk, secs, *toks):
    out = [kv(g.event(t, 0)) for t in toks]
    while secs > 0:
        step = min(2, secs)
        clk.adv(step); secs -= step
        out = [kv(g.event(t, 0)) for t in toks]
    return out


def spawn_all(g, host, reply):
    """the host spawns what it is asked for; returns the ids"""
    ids = []
    nid = int(reply["nid"])
    for kind, n in enumerate(int(x) for x in reply["want"].split(",")):
        for _ in range(n):
            r = ev(g, host, inf.SUB_SPAWNED, bytes([kind]) + nid.to_bytes(2, "little"))
            ids.append(nid); nid += 1
    return ids, r if ids else reply


# ------------------------------------------------------------------ wave plans
p1 = inf.wave_plan(1, 4)
check(p1[0] >= 6 and p1[1:] == [0, 0, 0, 0], "wave 1, 4 players: runners only")
check(inf.wave_plan(3, 4)[1] > 0 and inf.wave_plan(5, 4)[2] > 0, "clickers from wave 3, stalkers from wave 5")
check(inf.wave_plan(5, 4)[4] == 1 and inf.wave_plan(10, 4)[4] == 1 and inf.wave_plan(4, 4)[4] == 0, "a bloater on every 5th wave")
check(sum(inf.wave_plan(4, 8)) > sum(inf.wave_plan(4, 2)), "more players, bigger waves")
check(inf.wave_plan(7, 4)[3] >= 1 and inf.wave_plan(6, 4)[3] == 0, "shamblers from wave 7")

# ------------------------------------------------------------------ kinds: the disabled ones fold into clickers / runners
pl = inf.wave_plan(10, 4)
f = inf.fold(pl, {"runner", "clicker"})
check(sum(f) == sum(pl) and f[2:] == [0, 0, 0], "fold: stalkers / shamblers / bloaters become clickers, the wave keeps its size")
f = inf.fold(pl, {"runner"})
check(f[0] == sum(pl) and sum(f[1:]) == 0, "fold: runners only")
check(inf.Infected(log=lambda *a: None).kinds == {"runner", "clicker"}, "default kinds: runner, clicker (the first art roster)")
g0, c0 = inf.Infected(now=Clock(), log=lambda *a: None, waves=2, first_secs=0), None
g0.start("k", [A], mode="holdout"); kv(g0.event(A, 0))
r0 = kv(g0.event(A, inf.SUB_SPAWNED, 1, bytes([2]) + (1).to_bytes(2, "little")))
check(r0["alive"] == "0", "a spawn of a disabled kind (stalker) is refused")

# ------------------------------------------------------------------ other modes are not recorded
g, _ = mk()
check(g.start("m0", [A, B], mode="supply-raid") == "supply-raid" and not g.matches, "supply raid is not recorded")
check(kv(g.event(A, 0))["on"] == "0", "not an infected mode: on=0")

# ------------------------------------------------------------------ holdout: warm-up, wave 1, the cap
g, clk = mk()
g.start("m", [A, B], mode="holdout")
s = kv(g.event(A, 0))
check(s["on"] == "1" and s["mode"] == "holdout" and s["phase"] == "pre" and s["want"] == "0,0,0,0,0", "warm-up: nothing to spawn yet")
s = polls(g, clk, 6, A, B)[0]
check(s["phase"] == "wave" and s["wave"] == "1", "after the warm-up: wave 1")
cap = int(s["cap"])
check(cap == 4 + 2 * 2, "cap with 2 players = 8")
want = [int(x) for x in s["want"].split(",")]
check(sum(want) == min(cap, int(s["wtotal"])), "the host is asked for up to the cap")
ids, s = spawn_all(g, A, s)
s = kv(g.event(A, 0))
check(int(s["alive"]) == len(ids) and s["want"] == "0,0,0,0,0" or int(s["alive"]) == cap, "once at the cap the host is asked for nothing more")

# ------------------------------------------------------------------ kills free room; duplicate kill reports count once
first = ids[0]
r1 = ev(g, A, inf.SUB_KILLED, first.to_bytes(2, "little"))
r2 = ev(g, B, inf.SUB_KILLED, first.to_bytes(2, "little"))
check(r1["kills"] == "1" and r2["kills"] == "1", "a kill reported by two clients counts once")
check(int(r2["alive"]) == len(ids) - 1, "a kill frees a slot under the cap")

# ------------------------------------------------------------------ clear the wave -> break -> the dead come back next wave
ev(g, B, inf.SUB_DIED, bytes([1]))
s = kv(g.event(A, 0))
check(s["up"] == "1" and kv(g.event(B, 0))["out"] == "1", "a death: one player up, the dead one is out")
for _ in range(20):
    s = kv(g.event(A, 0))
    if s["phase"] != "wave":
        break
    for i in list(g.matches["m"]["alive"]):
        ev(g, A, inf.SUB_KILLED, i.to_bytes(2, "little"))
    s = kv(g.event(A, 0))
    if s["phase"] == "wave":
        spawn_all(g, A, s)
s = kv(g.event(A, 0))
check(s["phase"] == "break" and s["wave"] == "1", "the whole quota spawned and killed: break")
s = polls(g, clk, 11, A, B)[1]
check(s["phase"] == "wave" and s["wave"] == "2" and s["out"] == "0", "wave 2: the dead player is back")

# ------------------------------------------------------------------ everybody down = lost
ev(g, A, inf.SUB_DIED, bytes([2])); ev(g, B, inf.SUB_DIED, bytes([2]))
s = kv(g.event(A, 0))
check(s["result"] == "lost" and s["phase"] == "over", "every player down in a wave: the match is lost")
check(s["want"] == "0,0,0,0,0", "nothing spawns after the result")

# ------------------------------------------------------------------ surviving the last wave wins
g, clk = mk(waves=1)
g.start("m", [A], mode="holdout")
s = polls(g, clk, 6, A)[0]
for _ in range(30):
    if s["phase"] != "wave":
        break
    spawn_all(g, A, s)
    for i in list(g.matches["m"]["alive"]):
        ev(g, A, inf.SUB_KILLED, i.to_bytes(2, "little"))
    s = kv(g.event(A, 0))
check(s["result"] == "won", "the last wave cleared: won")

# ------------------------------------------------------------------ quota and phase guards on spawn reports
g, clk = mk()
g.start("m", [A, B], mode="holdout")
r = ev(g, A, inf.SUB_SPAWNED, bytes([0]) + (1).to_bytes(2, "little"))
check(r["alive"] == "0", "a spawn reported in the warm-up is not counted")
s = polls(g, clk, 6, A, B)[0]
r = ev(g, A, inf.SUB_SPAWNED, bytes([4]) + (2).to_bytes(2, "little"))
check(r["alive"] == "0", "a kind with no quota this wave (bloater, wave 1) is not counted")
r = ev(g, A, inf.SUB_SPAWNED, bytes([9]) + (3).to_bytes(2, "little"))
check(r["alive"] == "0", "an unknown kind is refused")

# ------------------------------------------------------------------ ids carry over to a new host
r = ev(g, A, inf.SUB_SPAWNED, bytes([0]) + (40).to_bytes(2, "little"))
check(r["nid"] == "41", "nid = the next free id, so a migrated host goes on from it")

# ------------------------------------------------------------------ join in progress waits for the break
g.roster("m", [A, B, C])
check(kv(g.event(C, 0))["out"] == "1", "a joiner in a running wave sits out until the break")

# ------------------------------------------------------------------ infested raid: cap and pacing
g, clk = mk()
g.start("r", [A, B, C, D], mode="infested-raid")
s = kv(g.event(A, 0))
check(s["mode"] == "infested-raid" and s["phase"] == "live" and s["cap"] == str(3 + 4 // 2), "raid: live at once, cap 3 + players / 2")
check(sum(int(x) for x in s["want"].split(",")) == 1, "raid: one spawn at a time")
ev(g, A, inf.SUB_SPAWNED, bytes([0]) + (1).to_bytes(2, "little"))
s = kv(g.event(A, 0))
check(s["want"] == "0,0,0,0,0", "raid: a gap between spawns")
clk.adv(inf.RAID_GAP)
s = kv(g.event(A, 0))
check(sum(int(x) for x in s["want"].split(",")) == 1, "raid: after the gap, the next one")
check(s["result"] == "-" and s["waves"] == "0", "raid: no waves, no result (Supply Raid ends the match)")
for _ in range(6):
    g.matches["r"]["players"].append(tok("x%d" % _))
check(int(kv(g.event(A, 0))["cap"]) <= 8, "raid cap stays at 8 or below")

# ------------------------------------------------------------------ env + parser
os.environ["T2R_HOLD_WAVES"] = "6"
check(inf.Infected(log=lambda *a: None).waves == 6, "T2R_HOLD_WAVES")
os.environ.pop("T2R_HOLD_WAVES")
pl = A.encode() + bytes([3]) + (5).to_bytes(2, "little") + (7).to_bytes(2, "little")
check(g.parse_request(pl) == (A, 3, 5, (7).to_bytes(2, "little")), "0xC2 payload parsed")
check(g.parse_request(b"z" * 65) is None, "non-hex token refused")

# ------------------------------------------------------------------ daemon over TCP (T2R_MODE=holdout)
import socket, struct, tempfile, threading, time  # noqa: E401,E402
import t2rtmp  # noqa: E402,F401
s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
os.environ.update(T2R_HOST="127.0.0.1", T2R_PORT=str(port), T2R_MODE="holdout", T2R_MAP="to1-school", T2R_MATCH_SIZE="2",
                  T2R_MIN_PLAYERS="2", T2R_QUEUE_SETTLE="0", T2R_FILL_WAIT="0", T2R_HOLD_FIRST_SECS="0")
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


op, r = req(0xC2, A.encode() + b"\x00\x00\x00")
check(op == 0xC3 and r["on"] == "0", "daemon: no match -> 0xC3 on=0")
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
op, r = req(0xC2, players[0].encode() + b"\x00\x00\x00")
check(r["on"] == "1" and r["mode"] == "holdout" and r["phase"] == "wave", "daemon: T2R_MODE=holdout + GAME-START = wave 1")
op, r = req(0xC2, players[0].encode() + bytes([2]) + struct.pack("<H", 1) + bytes([0]) + struct.pack("<H", int(r["nid"])))
check(r["alive"] == "1", "daemon: a spawn report over TCP")
st["token"] = players[0]
daemon.handle_batch(FakeConn(), ("127.0.0.1", 1), st, [(0x12, b"\x00")])
op, r = req(0xC2, players[1].encode() + b"\x00\x00\x00")
check(r["ended"] == "1", "daemon: host 0x12 ends the infected record")

print()
print("%d failed" % len(FAILS) if FAILS else "all passed")
sys.exit(1 if FAILS else 0)
