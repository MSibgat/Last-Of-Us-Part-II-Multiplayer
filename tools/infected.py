"""Infected director (HOLDOUT and INFESTED RAID game modes) - daemon side.

The server is the authority for WHAT exists: wave numbers, how many infected of which kind may be alive, ids, kills, the result.
The match HOST runs the infected (tools/ext/infected.c spawns them with the engine's own AI and tells the other clients through peer
messages); every client reports what it killed. The server never sees positions.

Kinds (index on the wire): 0 runner, 1 clicker, 2 stalker, 3 shambler, 4 bloater.

HOLDOUT (co-op: every player against the infected, friendly fire off):
  * warm-up (FIRST_SECS) -> wave 1 -> break (BREAK_SECS) -> wave 2 ... up to WAVES; surviving the last wave wins the match;
  * a wave has a quota per kind (wave_plan); the host is asked to keep at most `cap` alive at once (more players = a bigger cap and quota);
    a wave is over when its whole quota was spawned and killed;
  * nobody respawns during a wave; the dead come back at the break. Every player down at once (dead or gone) = the match is lost.
INFESTED RAID (Supply Raid with roaming infected; winmm's own Supply Raid rules end the match):
  * the host keeps up to `cap` infected alive (3 + players / 2, at most 8), one new spawn at most every RAID_GAP s, mostly runners.

Ops (t2r-ext's own short TCP connection, like Survivors / Interrogation):
  ext -> server  0xC2 [64B token][u8 sub][u16 seq][args]
                 sub 0 poll
                 sub 1 we died         [u8 wave]
                 sub 2 spawned (host)  [u8 kind][u16 id]     id from the reply's nid (the next free id), so a new host after a migration goes on
                 sub 3 killed          [u16 id]              any client: the first report of an id counts
  server -> ext  0xC3 ASCII "k=v k=v ..." (state_text); on=0 = not one of these modes
                 want=<r>,<c>,<s>,<sh>,<b> = how many of each kind the host should spawn NOW (quota left, capped by `cap` minus alive)

Settings (daemon env): T2R_HOLD_WAVES (10), T2R_HOLD_BREAK_SECS (25), T2R_HOLD_FIRST_SECS (15), T2R_INF_CAP_MAX (14),
T2R_INF_KINDS (runner,clicker): the kinds whose art the build loads (dc_data_patches INFECTED_*); a disabled kind's quota goes to the
clickers (else the runners), so a wave keeps its size.
Pure logic, no sockets: tools/tests/test_infected.py drives it with a fake clock.
"""
import os
import threading
import time

OP_REQ, OP_REPLY = 0xC2, 0xC3
SUB_POLL, SUB_DIED, SUB_SPAWNED, SUB_KILLED = 0, 1, 2, 3
HOLDOUT, RAID = "holdout", "infested-raid"
KINDS = ("runner", "clicker", "stalker", "shambler", "bloater")
PRESENT_SECS = 10.0
RAID_GAP = 6.0


def wave_plan(wave, players):
    """[runner, clicker, stalker, shambler, bloater] quota of a Holdout wave. Bigger every wave, scaled by the player count
    (0.5x alone .. 2x with 8); clickers from wave 3, stalkers from 5, shamblers from 7, a bloater on every 5th wave."""
    scale = max(0.5, min(2.0, players / 4.0))
    base = 6 + 3 * (wave - 1)
    clickers = int(base * 0.25) if wave >= 3 else 0
    stalkers = int(base * 0.15) if wave >= 5 else 0
    shamblers = (1 + (wave - 7) // 2) if wave >= 7 else 0
    bloaters = 1 if wave % 5 == 0 else 0
    runners = max(2, base - clickers - stalkers)
    plan = [runners, clickers, stalkers, shamblers, bloaters]
    return [max(0, round(n * scale)) if k < 3 else n for k, n in enumerate(plan)]


def fold(plan, kinds):
    """A wave plan with the disabled kinds' counts moved to the clickers (or the runners when clickers are off too)."""
    on = [KINDS[k] in kinds for k in range(len(KINDS))]
    out = [n if on[k] else 0 for k, n in enumerate(plan)]
    spill = sum(n for k, n in enumerate(plan) if not on[k])
    out[1 if on[1] else 0] += spill
    return out


class Infected:
    def __init__(self, waves=None, break_secs=None, first_secs=None, cap_max=None, kinds=None, now=time.time, log=print, keep=30.0):
        env = os.environ
        ks = kinds if kinds is not None else env.get("T2R_INF_KINDS", "runner,clicker")
        self.kinds = {k.strip() for k in ks.split(",") if k.strip() in KINDS} or {"runner"}
        self.waves = int(waves if waves is not None else env.get("T2R_HOLD_WAVES", "10"))
        self.break_secs = float(break_secs if break_secs is not None else env.get("T2R_HOLD_BREAK_SECS", "25"))
        self.first_secs = float(first_secs if first_secs is not None else env.get("T2R_HOLD_FIRST_SECS", "15"))
        self.cap_max = int(cap_max if cap_max is not None else env.get("T2R_INF_CAP_MAX", "14"))
        self.now = now
        self.log = log
        self.keep = keep
        self.lock = threading.Lock()
        self.matches = {}
        self.by_token = {}

    # ------------------------------------------------------------ match lifecycle
    def start(self, mid, players, team_of=lambda slot: slot % 2, mode=None):
        with self.lock:
            self._drop(mid)
            if mode not in (HOLDOUT, RAID):
                return mode
            t = self.now()
            rec = {"mode": mode, "players": list(players), "team": {p: team_of(i) for i, p in enumerate(players)}, "t0": t,
                   "phase": "pre" if mode == HOLDOUT else "live", "phase_at": t, "wave": 0, "quota": [0] * 5, "spawned": [0] * 5,
                   "alive": {}, "next_id": 1, "kills": 0, "kills_kind": [0] * 5, "down": set(), "seen": {}, "last_spawn": 0.0,
                   "result": "", "ended": None, "seq": {}}
            self.matches[mid] = rec
            for p in players:
                self.by_token[p] = mid
        self.log("INFECTED start", mid, mode, "players", len(players))
        return mode

    def roster(self, mid, players, team_of=lambda slot: slot % 2):
        with self.lock:
            r = self.matches.get(mid)
            if not r:
                return
            for i, p in enumerate(players):
                if p not in r["team"] and r["mode"] == HOLDOUT and r["phase"] == "wave":
                    r["down"].add(p)                       # a joiner in a running wave waits for the break
                r["team"][p] = team_of(i)
                self.by_token[p] = mid
            r["players"] = list(players)

    def end(self, mid, winner=None):
        with self.lock:
            r = self.matches.get(mid)
            if r and r["ended"] is None:
                r["ended"] = self.now()
                r["phase"] = "over"
                self.log("INFECTED end", mid, r["mode"], "result", r["result"] or "-", "wave", r["wave"], "kills", r["kills"])

    def drop(self, mid):
        with self.lock:
            self._drop(mid)

    def _drop(self, mid):
        r = self.matches.pop(mid, None)
        if r:
            for p in r["players"]:
                if self.by_token.get(p) == mid:
                    self.by_token.pop(p, None)

    def _rec(self, token):
        mid = self.by_token.get(token)
        r = self.matches.get(mid) if mid is not None else None
        if r and r["ended"] is not None and self.now() - r["ended"] > self.keep:
            self._drop(mid)
            return None
        return r

    # ------------------------------------------------------------ rules
    def present(self, r, p):
        seen = max(r["seen"].get(p, 0.0), r["t0"] + (self.first_secs if r["mode"] == HOLDOUT else 0.0))
        return self.now() - seen < PRESENT_SECS

    def here(self, r):
        return [p for p in r["players"] if self.present(r, p)]

    def cap(self, r):
        n = max(1, len(self.here(r)))
        if r["mode"] == RAID:
            return min(8, 3 + n // 2)
        return min(self.cap_max, 4 + 2 * n)

    def want(self, r):
        """How many of each kind the host should spawn now."""
        room = self.cap(r) - len(r["alive"])
        out = [0] * 5
        if room <= 0 or r["result"] or r["ended"] is not None:
            return out
        if r["mode"] == RAID:
            if self.now() - r["last_spawn"] < RAID_GAP:
                return out
            # mostly runners; a clicker every 4th spawn, a stalker every 7th
            k = r["next_id"]
            pick = 2 if k % 7 == 0 else 1 if k % 4 == 0 else 0
            if KINDS[pick] not in self.kinds:
                pick = 1 if "clicker" in self.kinds else 0
            out[pick] = 1
            return out
        if r["phase"] != "wave":
            return out
        for k in (4, 3, 2, 1, 0):                      # the big ones first, so the cap never starves the boss of a wave
            n = min(room, r["quota"][k] - r["spawned"][k])
            if n > 0:
                out[k] = n
                room -= n
        return out

    def tick(self, r):
        if r["ended"] is not None or r["result"] or r["mode"] != HOLDOUT:
            return
        now = self.now()
        if r["phase"] in ("pre", "break"):
            if now - r["phase_at"] >= (self.first_secs if r["phase"] == "pre" else self.break_secs):
                r["wave"] += 1
                r["phase"] = "wave"
                r["phase_at"] = now
                r["quota"] = fold(wave_plan(r["wave"], len(self.here(r)) or len(r["players"])), self.kinds)
                r["spawned"] = [0] * 5
                r["down"] = set()
                self.log("INFECTED holdout wave", r["wave"], "quota", r["quota"], "cap", self.cap(r))
            return
        here = self.here(r)
        if here and all(p in r["down"] for p in here):
            r["result"] = "lost"
            r["phase"] = "over"
            self.log("INFECTED holdout lost at wave", r["wave"], "kills", r["kills"])
            return
        if not here:
            r["result"] = "lost"
            r["phase"] = "over"
            return
        if r["spawned"] == r["quota"] and not r["alive"]:
            if r["wave"] >= self.waves:
                r["result"] = "won"
                r["phase"] = "over"
                self.log("INFECTED holdout won -", r["wave"], "waves, kills", r["kills"])
            else:
                r["phase"] = "break"
                r["phase_at"] = now
                self.log("INFECTED holdout wave", r["wave"], "cleared - break")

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
                if sub != SUB_POLL and r["ended"] is None and not r["result"] and self.is_new(r, token, seq):
                    self._apply(r, token, sub, args)
                self.tick(r)
            return self._text(r, token)

    def _apply(self, r, token, sub, args):
        if sub == SUB_DIED:
            if r["mode"] == HOLDOUT and r["phase"] == "wave" and (not args or args[0] == (r["wave"] & 0xFF)):
                r["down"].add(token)
        elif sub == SUB_SPAWNED and len(args) >= 3:
            kind, iid = args[0], int.from_bytes(args[1:3], "little")
            if kind >= len(KINDS) or KINDS[kind] not in self.kinds or iid in r["alive"] or iid < 1:
                return
            if r["mode"] == HOLDOUT and (r["phase"] != "wave" or r["spawned"][kind] >= r["quota"][kind]):
                return                                     # over quota / between waves: not counted (the host kills it)
            r["alive"][iid] = kind
            r["spawned"][kind] += 1
            r["next_id"] = max(r["next_id"], iid + 1) & 0xFFFF or 1
            r["last_spawn"] = self.now()
        elif sub == SUB_KILLED and len(args) >= 2:
            iid = int.from_bytes(args[0:2], "little")
            kind = r["alive"].pop(iid, None)
            if kind is not None:
                r["kills"] += 1
                r["kills_kind"][kind] += 1

    def _text(self, r, token):
        if not r:
            return "on=0"
        hold = r["mode"] == HOLDOUT
        left = 0
        if hold and r["phase"] in ("pre", "break"):
            left = max(0, int((self.first_secs if r["phase"] == "pre" else self.break_secs) - (self.now() - r["phase_at"])))
        here = self.here(r)
        total = sum(r["quota"])
        f = {"on": 1, "mode": r["mode"], "phase": r["phase"], "wave": r["wave"], "waves": self.waves if hold else 0,
             "alive": len(r["alive"]), "cap": self.cap(r), "want": ",".join(str(n) for n in self.want(r)), "nid": r["next_id"],
             "left": left, "kills": r["kills"], "wkills": sum(r["spawned"]) - len(r["alive"]) if hold else 0, "wtotal": total,
             "up": sum(1 for p in here if p not in r["down"]), "here": len(here), "out": int(token in r["down"]),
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
