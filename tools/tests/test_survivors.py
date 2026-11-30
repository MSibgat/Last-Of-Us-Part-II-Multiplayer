"""Offline tests for the Survivors game mode (tools/survivors.py): rounds, eliminations, the round clock, intermissions, the match
win, players who leave or join in progress, resent events, and the 0xAC payload parser. Pure logic with a fake clock.
Run: python tools/tests/test_survivors.py"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import survivors as sv  # noqa: E402

FAILS = []


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def tok(name):
    return (name.encode().hex() + "0123456789abcdef" * 8)[:64]


A, B, C, D, E = tok("Alice"), tok("Bob"), tok("Carol"), tok("Dave"), tok("Erin")   # slots 0..3: teams 0 1 0 1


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
    kw.setdefault("target", 2); kw.setdefault("round_secs", 60); kw.setdefault("inter_secs", 5); kw.setdefault("first_secs", 10)
    return sv.Survivors(now=clk, log=lambda *a: None, **kw), clk


def poll_all(g, *toks):
    return [kv(g.event(t, sv.SUB_POLL)) for t in toks]


def run(g, clk, secs, *toks):
    """let `secs` pass with every client polling every 2 s, as the ext does (1/s); returns the last replies"""
    out = poll_all(g, *toks)
    while secs > 0:
        step = min(2, secs)
        clk.adv(step); secs -= step
        out = poll_all(g, *toks)
    return out


seqs = {}


def died(g, t, rnd):
    seqs[t] = seqs.get(t, 0) + 1
    return kv(g.event(t, sv.SUB_DIED, seqs[t], bytes([rnd])))


# ------------------------------------------------------------------ other modes are not recorded
g, _ = mk()
check(g.start("m0", [A, B], mode="supply-raid") == "supply-raid", "supply raid start passes through")
check(kv(g.event(A, 0))["on"] == "0", "not a Survivors match: on=0 (the ext stays off)")
check(g.start("m0", [A, B], mode="interrogation") == "interrogation" and not g.matches, "interrogation is not recorded either")

# ------------------------------------------------------------------ round 1: the warm-up, then live
g, clk = mk()
check(g.start("m", [A, B, C, D], mode="survivors") == "survivors", "survivors match starts")
s = kv(g.event(A, 0))
check(s["on"] == "1" and s["phase"] == "pre" and s["round"] == "1", "first poll: round 1 waits for everybody to load in")
check(s["team"] == "0" and kv(g.event(B, 0))["team"] == "1", "teams from the slots")
clk.adv(10)
s = poll_all(g, A, B, C, D)[0]
check(s["phase"] == "live" and s["s0"] == "2" and s["s1"] == "2", "after the warm-up: round 1 live, 2 v 2 standing")
check(s["left"] == "60", "round clock starts full")

# ------------------------------------------------------------------ an elimination wins the round
died(g, B, 1)
s = poll_all(g, A, B, C, D)
check(s[0]["s1"] == "1" and s[1]["out"] == "1" and s[0]["out"] == "0", "a death: the team is one down, the dead player is out")
died(g, D, 1)
s = kv(g.event(A, 0))
check(s["phase"] == "inter" and s["w0"] == "1" and s["last"] == "0", "team 1 eliminated: round to team 0, intermission")
check(kv(g.event(B, 0))["out"] == "1", "the dead stay out through the intermission")

# ------------------------------------------------------------------ a resent / stale death does not count again
clk.adv(5)
s = poll_all(g, A, B, C, D)[0]
check(s["phase"] == "live" and s["round"] == "2" and s["s0"] == "2" and s["s1"] == "2", "after the intermission: round 2, everybody back")
seqs[B] -= 1
r = died(g, B, 1)                                    # the same event again (same seq) for the old round
check(r["s1"] == "2", "a resent event is booked once")
r = died(g, B, 1)                                    # a new seq but for round 1: late
check(r["s1"] == "2", "a death reported for an older round is ignored")

# ------------------------------------------------------------------ the round clock: more standing takes it, equal = drawn
died(g, A, 2)
s = run(g, clk, 60, A, B, C, D)[0]
check(s["phase"] == "inter" and s["w1"] == "1" and s["last"] == "1", "time: 1 v 2 standing -> round to team 1")
run(g, clk, 5, A, B, C, D)
s = run(g, clk, 60, A, B, C, D)[0]
check(s["phase"] == "inter" and s["last"] == "-1" and s["w0"] == "1" and s["w1"] == "1", "time with equal standing: drawn, nobody scores")

# ------------------------------------------------------------------ the match win
run(g, clk, 5, A, B, C, D)
died(g, A, 4)
died(g, C, 4)
s = kv(g.event(B, 0))
check(s["win"] == "1" and s["phase"] == "over" and s["w1"] == "2", "team 1 reaches the target: it takes the match (win=1)")
died(g, B, 4)
check(kv(g.event(B, 0))["w0"] == "1", "nothing is booked after the win")
g.end("m", 1)
clk.adv(31)
check(kv(g.event(A, 0))["on"] == "0", "an ended match is dropped after keep")

# ------------------------------------------------------------------ a player who stops polling is gone
g, clk = mk()
g.start("m", [A, B, C, D], mode="survivors")
clk.adv(10)
poll_all(g, A, B, C, D)
for _ in range(3):
    clk.adv(4)
    poll_all(g, A, B, C)                             # Dave's client went silent
s = kv(g.event(A, 0))
check(s["s1"] == "1" and s["n1"] == "1", "a player silent for PRESENT_SECS no longer stands")
died(g, B, 1)
check(kv(g.event(A, 0))["phase"] == "inter", "his team's last player dies: the round ends")

# ------------------------------------------------------------------ a whole team leaving ends the match
g, clk = mk()
g.start("m", [A, B], mode="survivors")
clk.adv(10)
poll_all(g, A, B)
for _ in range(3):
    clk.adv(4)
    poll_all(g, A)
check(kv(g.event(A, 0))["win"] == "0", "the other team is gone: team 0 takes the match")

# ------------------------------------------------------------------ both teams out at once: drawn round
g, clk = mk()
g.start("m", [A, B], mode="survivors")
clk.adv(10)
poll_all(g, A, B)
with g.lock:
    g.matches["m"]["down"].update({A, B})            # (both deaths land between two ticks)
s = kv(g.event(A, 0))
check(s["phase"] == "inter" and s["last"] == "-1", "both teams out together: the round is drawn")

# ------------------------------------------------------------------ join in progress sits out the running round
g, clk = mk()
g.start("m", [A, B, C, D], mode="survivors")
clk.adv(10)
poll_all(g, A, B, C, D)
g.roster("m", [A, B, C, D, E])                       # Erin joins in slot 4 (team 0)
s = kv(g.event(E, 0))
check(s["on"] == "1" and s["team"] == "0" and s["out"] == "1" and s["s0"] == "2", "a joiner sits out the running round")
died(g, B, 1); died(g, D, 1)
clk.adv(5)
s = poll_all(g, A, B, C, D, E)[4]
check(s["round"] == "2" and s["out"] == "0" and s["s0"] == "3", "the joiner plays from the next round")

# ------------------------------------------------------------------ settings from the environment
os.environ["T2R_SURV_TARGET"] = "3"
os.environ["T2R_SURV_ROUND_SECS"] = "90"
g2 = sv.Survivors(log=lambda *a: None)
check(g2.target == 3 and g2.round_secs == 90.0, "T2R_SURV_TARGET / T2R_SURV_ROUND_SECS")
os.environ.pop("T2R_SURV_TARGET"); os.environ.pop("T2R_SURV_ROUND_SECS")
check(sv.Survivors(log=lambda *a: None).target == 4, "default: first to 4 rounds (2013)")

# ------------------------------------------------------------------ payload parser
pl = A.encode() + bytes([1]) + (7).to_bytes(2, "little") + bytes([3])
check(g.parse_request(pl) == (A, 1, 7, bytes([3])), "0xAC payload: token, sub, seq, args")
check(g.parse_request(b"x" * 64 + b"\x00") is None, "a non-hex token is refused")
check(g.parse_request(b"\x00" * 10) is None, "a short payload is refused")

# ------------------------------------------------------------------ the daemon: op 0xAC over TCP, GAME-START, deaths, 0x12
import socket, struct, tempfile, threading, time  # noqa: E401,E402
sys.path.insert(0, os.path.dirname(HERE))
import t2rtmp  # noqa: E402,F401  (temp hygiene: tools/t2rtmp.py)
s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
os.environ.update(T2R_HOST="127.0.0.1", T2R_PORT=str(port), T2R_MODE="survivors", T2R_MAP="to1-school", T2R_MATCH_SIZE="2",
                  T2R_MIN_PLAYERS="2", T2R_QUEUE_SETTLE="0", T2R_FILL_WAIT="0", T2R_SURV_FIRST_SECS="0", T2R_SURV_TARGET="2")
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


op, r = req(0xAC, A.encode() + b"\x00\x00\x00")
check(op == 0xAD and r["on"] == "0", "daemon: no match -> 0xAD on=0")
now = time.time()
for t in (A, B):
    daemon.PRES.touch(t, "x"); daemon.MM.queue[t] = now; daemon.MM.seen[t] = now; daemon.MM.settle[t] = 0
mid, players = daemon.MM.try_form()
check(bool(mid) and sorted(players) == sorted([A, B]), "daemon: match formed")
st = {"token": None, "name": "x", "session": False, "authed": True, "is_bridge": False}


class FakeConn:
    def sendall(self, b):
        pass


for t in players:
    st["token"] = t
    daemon.handle_batch(FakeConn(), ("127.0.0.1", 1), st, [(0x09, b"")])
p0, p1 = players
req(0xAC, p1.encode() + b"\x00\x00\x00")
op, r = req(0xAC, p0.encode() + b"\x00\x00\x00")
check(r["on"] == "1" and r["mode"] == "survivors" and r["phase"] == "live", "daemon: T2R_MODE=survivors + GAME-START = a live Survivors round")
op, r = req(0xAC, p1.encode() + bytes([1]) + struct.pack("<H", 1) + bytes([1]))
check(r["phase"] == "inter" and r["w%d" % int(r["team"]) ] == "0", "daemon: a death over TCP ends the 1 v 1 round")
st["token"] = p0
daemon.handle_batch(FakeConn(), ("127.0.0.1", 1), st, [(0x12, b"\x00")])
op, r = req(0xAC, p1.encode() + b"\x00\x00\x00")
check(r["ended"] == "1", "daemon: host 0x12 ends the Survivors record")

print()
print("%d failed" % len(FAILS) if FAILS else "all passed")
sys.exit(1 if FAILS else 0)
