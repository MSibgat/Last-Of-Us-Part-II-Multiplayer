"""Survivors (TLOU 2013 Factions game mode) - daemon side.

Rules kept by the server (the authority for rounds and score; clients only report their own deaths):
  * a match is a series of rounds; inside a round nobody respawns;
  * a round ends when one team has nobody left standing (died this round, or gone: no poll for PRESENT_SECS);
    when the round clock runs out first, the team with more players standing takes it, equal = nobody scores;
  * the first team to TARGET round wins takes the match (2013: first to 4 = best of 7);
  * between rounds an INTERMISSION of a few seconds: the clients respawn the dead and heal the living;
  * a player who joins in progress sits out the round it joins in (counts as down) and plays from the next one.
The clients act on the reply (tools/ext/survivors.c): while a round is live the host holds every respawn and keeps both team
reinforcement pools at 1 (winmm never sees a team out of lives, so it never ends the match on its own); at the intermission it
grants the held respawns; at win=<team> every client calls winmm's match end FUN_180062b00(team), as Interrogation does.

Ops (t2r-ext's own short TCP connection, like the Interrogation ops):
  ext -> server  0xAC [64B token][u8 sub][u16 seq][args]
                 sub 0 poll
                 sub 1 we died   [u8 round] (a death reported for an older round is ignored)
                 seq = per-client event counter (1..65535, wraps): an event resent after a lost reply is booked once
  server -> ext  0xAD ASCII "k=v k=v ..." (state_text)
                 on=0 when the player's match is not a Survivors match (the ext stays off)

Settings (daemon env): T2R_SURV_TARGET round wins to take the match (4), T2R_SURV_ROUND_SECS round clock (150),
T2R_SURV_INTER_SECS intermission (7), T2R_SURV_FIRST_SECS delay before round 1 while every client loads in (12).

Pure logic, no sockets: tools/tests/test_survivors.py drives it with a fake clock.
"""
import os
import threading
import time

OP_REQ, OP_REPLY = 0xAC, 0xAD
SUB_POLL, SUB_DIED = 0, 1
MODE = "survivors"
PRESENT_SECS = 10.0          # a player whose client has not polled for this long is gone (left / crashed): not standing


class Survivors:
    def __init__(self, target=None, round_secs=None, inter_secs=None, first_secs=None, now=time.time, log=print, keep=30.0):
        env = os.environ
        self.target = int(target if target is not None else env.get("T2R_SURV_TARGET", "4"))
        self.round_secs = float(round_secs if round_secs is not None else env.get("T2R_SURV_ROUND_SECS", "150"))
        self.inter_secs = float(inter_secs if inter_secs is not None else env.get("T2R_SURV_INTER_SECS", "7"))
        self.first_secs = float(first_secs if first_secs is not None else env.get("T2R_SURV_FIRST_SECS", "12"))
        self.now = now
        self.log = log
        self.keep = keep               # an ended match answers polls this long (late clients see the win)
        self.lock = threading.Lock()
        self.matches = {}              # mid -> record
        self.by_token = {}             # token -> mid

    # ------------------------------------------------------------ match lifecycle
    def start(self, mid, players, team_of=lambda slot: slot % 2, mode=None):
        """The match went live. Only Survivors matches are recorded. Returns the mode."""
        with self.lock:
            self._drop(mid)
            if mode != MODE:
                return mode
            t = self.now()
            rec = {"players": list(players), "team": {p: team_of(i) for i, p in enumerate(players)},
                   "t0": t, "round": 1, "phase": "pre", "phase_at": t, "wins": [0, 0], "down": set(),
                   "seen": {}, "sit_out": set(), "last": None, "win": -1, "ended": None, "seq": {}}
            self.matches[mid] = rec
            for p in players:
                self.by_token[p] = mid
        self.log("SURVIVORS start", mid, "players", len(players), "target", self.target, "round", self.round_secs, "s")
        return mode

    def roster(self, mid, players, team_of=lambda slot: slot % 2):
        """Join in progress: the match's player list changed in place (slot = index). A newcomer sits out the running round."""
        with self.lock:
            r = self.matches.get(mid)
            if not r:
                return
            for i, p in enumerate(players):
                if p not in r["team"] and r["phase"] == "live":
                    r["sit_out"].add(p)
                r["team"][p] = team_of(i)
                self.by_token[p] = mid
            r["players"] = list(players)
        self.log("SURVIVORS roster", mid, "now", len(players), "slots")

    def end(self, mid, winner=None):
        """The host's op 0x12 arrived (or the match was closed): freeze the record (dropped after `keep` s)."""
        with self.lock:
            r = self.matches.get(mid)
            if r and r["ended"] is None:
                r["ended"] = self.now()
                if r["win"] < 0 and winner in (0, 1):
                    r["win"] = winner
                r["phase"] = "over"
                self.log("SURVIVORS end", mid, "winner", r["win"], "rounds", r["wins"])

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
        """The player's client is still here: it polled lately. Clients do not poll on the loading screen, so the silence is only
        counted from the end of the warm-up (a slow loader is not 'gone' the moment round 1 starts)."""
        seen = max(r["seen"].get(p, 0.0), r["t0"] + self.first_secs)
        return self.now() - seen < PRESENT_SECS

    def standing(self, r, team):
        """Players of `team` still in the round: on the team, present, not down this round, not sitting this round out."""
        return sum(1 for p, t in r["team"].items() if t == team and p in r["players"] and self.present(r, p)
                   and p not in r["down"] and p not in r["sit_out"])

    def members(self, r, team):
        return sum(1 for p, t in r["team"].items() if t == team and p in r["players"] and self.present(r, p))

    def round_left(self, r):
        return max(0.0, self.round_secs - (self.now() - r["phase_at"])) if r["phase"] == "live" else 0.0

    def tick(self, r):
        """Advance the round state machine to now. Called under the lock on every request."""
        if r["ended"] is not None or r["win"] >= 0:
            return
        now = self.now()
        if r["phase"] == "pre" and now - r["phase_at"] >= self.first_secs:
            self._begin_round(r, now)
        elif r["phase"] == "inter" and now - r["phase_at"] >= self.inter_secs:
            r["round"] += 1
            self._begin_round(r, now)
        if r["phase"] != "live":
            return
        s0, s1 = self.standing(r, 0), self.standing(r, 1)
        m0, m1 = self.members(r, 0), self.members(r, 1)
        if m0 == 0 or m1 == 0:                       # a whole team left: the other takes the match
            if m0 or m1:
                self._finish(r, 0 if m0 else 1, "the other team left")
            return
        if s0 == 0 or s1 == 0:
            self._round_over(r, 1 if s0 == 0 else 0, "eliminated" if (s0 == 0) != (s1 == 0) else "both out", tie=s0 == s1)
        elif self.round_left(r) <= 0.0:
            self._round_over(r, 0 if s0 > s1 else 1, "time (%d v %d standing)" % (s0, s1), tie=s0 == s1)

    def _begin_round(self, r, now):
        r["phase"] = "live"
        r["phase_at"] = now
        r["down"] = set()
        r["sit_out"] = set()
        self.log("SURVIVORS round", r["round"], "live - score", r["wins"])

    def _round_over(self, r, winner, why, tie=False):
        if tie:
            r["last"] = -1
            self.log("SURVIVORS round", r["round"], "drawn -", why)
        else:
            r["wins"][winner] += 1
            r["last"] = winner
            self.log("SURVIVORS round", r["round"], "to team", winner, "-", why, "- score", r["wins"])
            if r["wins"][winner] >= self.target:
                self._finish(r, winner, "%d rounds" % self.target)
                return
        r["phase"] = "inter"
        r["phase_at"] = self.now()

    def _finish(self, r, winner, why):
        r["win"] = winner
        r["phase"] = "over"
        r["phase_at"] = self.now()
        self.log("SURVIVORS team", winner, "takes the match -", why, "- score", r["wins"])

    def is_new(self, r, token, seq):
        if not seq:
            return True
        last = r["seq"].get(token)
        if last is not None and not (0 < ((seq - last) & 0xFFFF) < 0x8000):
            return False
        r["seq"][token] = seq
        return True

    def event(self, token, sub, seq=0, args=b""):
        """One request from a client. Returns the reply text."""
        with self.lock:
            r = self._rec(token)
            if r:
                r["seen"][token] = self.now()
                if sub == SUB_DIED and r["ended"] is None and r["win"] < 0 and self.is_new(r, token, seq):
                    rnd = args[0] if args else r["round"] & 0xFF
                    if r["phase"] == "live" and rnd == (r["round"] & 0xFF):
                        r["down"].add(token)
                self.tick(r)
            return self._text(r, token)

    def _text(self, r, token):
        if not r:
            return "on=0 mode=supply-raid"
        f = {"on": 1, "mode": MODE, "team": r["team"].get(token, 0), "round": r["round"], "phase": r["phase"],
             "w0": r["wins"][0], "w1": r["wins"][1], "s0": self.standing(r, 0), "s1": self.standing(r, 1),
             "n0": self.members(r, 0), "n1": self.members(r, 1), "left": int(self.round_left(r)), "target": self.target,
             "last": -2 if r["last"] is None else r["last"], "out": int(token in r["down"] or token in r["sit_out"]),
             "win": r["win"], "ended": int(r["ended"] is not None), "seq": r["seq"].get(token, 0)}
        return " ".join("%s=%s" % kv for kv in f.items())

    def parse_request(self, pl):
        """0xAC payload -> (token, sub, seq, args) or None."""
        if len(pl) < 65:
            return None
        token = pl[:64].decode("latin1", "ignore")
        if not all(ch in "0123456789abcdefABCDEF" for ch in token):
            return None
        sub = pl[64]
        seq = int.from_bytes(pl[65:67], "little") if len(pl) >= 67 else 0
        return token, sub, seq, pl[67:]
