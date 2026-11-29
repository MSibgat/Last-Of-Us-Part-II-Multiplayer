"""Virtual slots: 50-100 players on one map while the engine and winmm only ever hold K player slots per client.

Why: winmm's session (the spec net::session, widened by tools/features/slots8.py) holds 8..16 slots, every slot costs a full player
puppet on every client (animation, physics, cloth, network updates, on screen or not), and a full mesh of 100 peers is 4950 links. A large Expedition
cannot be one winmm match. Instead every client lives in its OWN K-slot view of a shared world:

  * local slot 0 is always the client itself; local slots 1..K-1 hold the players nearest to it (crewmates first, but never more than
    K - 1 - STRANGER_SLOTS of them, so a crew of 8 still meets other crews; the rest of the crew are HUD markers), so the engine never runs
    more than K puppets and the radar / name tags / hits work exactly as in a normal match;
  * views are SYMMETRIC: if A sees B, B sees A (a hit, a melee pair, a revive and replication all need both ends), so each player has at
    most K - 1 links and a link exists on both sides or not at all;
  * links are sticky (hysteresis): a link lives until the pair is KEEP_M apart, and a full view only swaps its farthest link for a much
    closer player (SWAP_RATIO) after the link has lived DWELL_S; a puppet popping in and out every second would be worse than a far one;
  * all game traffic goes through the server relay, which owns the views: a packet [02][sid][src][dst] from player A addressed to A's
    local slot d is sent to the player B that holds it, rewritten as [02][sid of B][A's local slot in B's view][0]. Players who do not see
    each other exchange nothing (out of range is out of the game, which is what keeps 100 players cheap: about K - 1 streams per client).

Every client therefore has its own relay session id (sid). This module is pure logic (no sockets): positions come from the clients
(Expedition polls carry the district and x / z), the relay asks route(); tools/tests/test_vslots.py drives it with a fake clock.

STAND-INS (the second tier). Players in sight but outside the K full slots are still SEEN: each client spawns lightweight stand-ins for
them (an engine character with no AI, driven by the server; tools/ext/expedition.c), so a crowd of 100 shows as the K nearest full players
plus as many stand-ins as the engine can carry (PROXY_MAX, to be measured in game: 20 / 40 / 60 on the Seattle hub). Their state comes from the
clients over the relay's UDP socket at ~5 Hz (op 0x06 STATE) and goes back to each client as one packet of its nearest stand-ins (op 0x07,
pack_proxies). Shooting a stand-in is a server-checked hit (expedition.py SUB_HIT) that the victim's client applies; when a stand-in comes
close it becomes a full slot (the views above) and the farthest full slot becomes a stand-in.

Open questions for the client side (need the private re/ notes): which T2RO messages carry slot numbers INSIDE the payload (those would
need the same rewrite), how a local slot's puppet is swapped to a new player in place (look, name, team) without a rejoin, and what
winmm's host role means when nobody shares a session (the server is the authority for everything an Expedition host decided).
"""
import time

K = 16                   # engine / winmm slots per client (slots8.py N, 8..16): with 16 a crew of 8 and the 8 nearest others are full players
VIEW_M = 120.0           # a new link needs the pair this close
CREW_VIEW_M = 300.0      # ... or this close for crewmates (they come first: radar, revives)
KEEP_M = 160.0           # a link lives until the pair is this far apart
CREW_BONUS_M = 80.0      # crewmates rank as if this much closer
DWELL_S = 4.0            # a link younger than this is never swapped out
SWAP_RATIO = 0.5         # a full view swaps its farthest link for a player closer than this share of that link's distance
GONE_S = 10.0            # no position for this long = out of the world
SIGHT_M = 300.0          # stand-ins: players this close (and not in a full slot) are shown
PROXY_MAX = 40           # stand-ins per client at most (T2R_EXP_PROXIES): the engine's real limit is measured in game, not known
STRANGER_SLOTS = 2       # slots a view always keeps for players outside its crew: with crews of 8 and K = 8 the crew alone would fill
                         # every view and nobody would ever meet an enemy. Crewmates past the cap are HUD markers (server positions).


def dist(a, b):
    dx, dz = a[0] - b[0], a[1] - b[1]
    return (dx * dx + dz * dz) ** 0.5


class World:
    def __init__(self, k=K, now=time.time, log=lambda *a: None):
        self.k = k
        self.crew_cap = max(1, k - 1 - STRANGER_SLOTS)
        self.now = now
        self.log = log
        self.players = {}        # gid -> {"pos": (x, z), "crew": c, "seen": t, "sid": relay sid}
        self.links = {}          # gid -> {other gid: link time}
        self.slots = {}          # gid -> {local slot: other gid}   (slot 0 = itself, implicit)
        self.by_sid = {}
        self.events = {}         # gid -> [(local slot, gid or None)] since the client last asked (None = the slot emptied)

    # ------------------------------------------------------------ players
    def join(self, gid, crew, sid):
        self.players[gid] = {"pos": None, "crew": crew, "seen": self.now(), "sid": sid, "y": 0.0, "yaw": 0.0, "anim": 0, "flags": 0,
                             "pid": len(self.by_sid) & 0xFF, "side": 0}
        self.links.setdefault(gid, {})
        self.slots.setdefault(gid, {})
        self.events.setdefault(gid, [])
        self.by_sid[sid] = gid

    def leave(self, gid):
        for o in list(self.links.get(gid, {})):
            self._unlink(gid, o)
        p = self.players.pop(gid, None)
        if p:
            self.by_sid.pop(p["sid"], None)
        self.links.pop(gid, None)
        self.slots.pop(gid, None)
        self.events.pop(gid, None)

    def move(self, gid, x, z, y=None, yaw=None, anim=None, flags=None):
        p = self.players.get(gid)
        if p:
            p["pos"] = (float(x), float(z))
            p["seen"] = self.now()
            for k, v in (("y", y), ("yaw", yaw), ("anim", anim), ("flags", flags)):
                if v is not None:
                    p[k] = v

    def proxies(self, gid, max_n=PROXY_MAX, sight=SIGHT_M):
        """The stand-ins of `gid`: players within `sight` that are not in its full view, nearest first, at most max_n (not symmetric:
        a stand-in is only drawn, never linked)."""
        p = self.players.get(gid)
        if not p or p["pos"] is None:
            return []
        out = []
        for o, q in self.players.items():
            if o == gid or q["pos"] is None or o in self.links.get(gid, {}):
                continue
            d = dist(p["pos"], q["pos"])
            if d <= sight:
                out.append((d, o))
        out.sort()
        return [o for _d, o in out[:max_n]]

    def pack_proxies(self, gid, max_n=PROXY_MAX):
        """Relay op 0x07 to `gid`: [07][u8 n] n x [u8 pid][i16 x*10][i16 y*10][i16 z*10][u8 yaw * 256 / 2pi][u8 anim][u8 flags]
        flags: bit 0 = a crewmate, bits 1-2 = clan side (0 none, 1 WLF, 2 Seraphite), bit 3 = down, bits 4-7 = the player's own flags."""
        import math
        me = self.players.get(gid)
        ids = self.proxies(gid, max_n)
        b = bytearray([0x07, len(ids)])
        for o in ids:
            q = self.players[o]
            c = lambda v: max(-32768, min(32767, int(round(v * 10))))      # noqa: E731
            yaw = int(round((q["yaw"] % (2 * math.pi)) * 256 / (2 * math.pi))) & 0xFF
            fl = (1 if me and q["crew"] == me["crew"] else 0) | (q["side"] & 3) << 1 | (q["flags"] & 0x0F) << 4
            b += bytes([q["pid"]]) + c(q["pos"][0]).to_bytes(2, "little", signed=True) + c(q["y"]).to_bytes(2, "little", signed=True) \
                + c(q["pos"][1]).to_bytes(2, "little", signed=True) + bytes([yaw, q["anim"] & 0xFF, fl])
        return bytes(b)

    def state(self, data):
        """Relay op 0x06 STATE [06][u32 sid][f32 x y z][f32 yaw][u8 anim][u8 flags] -> (gid, the 0x07 reply) or None."""
        import struct
        if len(data) < 23 or data[0] != 0x06:
            return None
        sid = int.from_bytes(data[1:5], "little")
        g = self.by_sid.get(sid)
        if g is None:
            return None
        x, y, z, yaw = struct.unpack_from("<4f", data, 5)
        if not all(abs(v) < 1e6 for v in (x, y, z, yaw)):
            return None
        self.move(g, x, z, y=y, yaw=yaw, anim=data[21], flags=data[22])
        return g, self.pack_proxies(g)

    # ------------------------------------------------------------ links
    def _free_slot(self, gid):
        used = self.slots[gid]
        return next((s for s in range(1, self.k) if s not in used), None)

    def _link(self, a, b):
        sa, sb = self._free_slot(a), self._free_slot(b)
        if sa is None or sb is None:
            return False
        t = self.now()
        self.links[a][b] = self.links[b][a] = t
        self.slots[a][sa] = b
        self.slots[b][sb] = a
        self.events[a].append((sa, b))
        self.events[b].append((sb, a))
        return True

    def _unlink(self, a, b):
        self.links.get(a, {}).pop(b, None)
        self.links.get(b, {}).pop(a, None)
        for x, y in ((a, b), (b, a)):
            for s, o in list(self.slots.get(x, {}).items()):
                if o == y:
                    del self.slots[x][s]
                    self.events[x].append((s, None))

    def _score(self, a, b):
        pa, pb = self.players[a], self.players[b]
        d = dist(pa["pos"], pb["pos"])
        return d - (CREW_BONUS_M if pa["crew"] == pb["crew"] else 0.0), d

    def crew_links(self, a):
        c = self.players[a]["crew"]
        return sum(1 for o in self.links[a] if self.players.get(o, {}).get("crew") == c)

    def _reach(self, a, b):
        return CREW_VIEW_M if self.players[a]["crew"] == self.players[b]["crew"] else VIEW_M

    def update(self):
        """Recompute the views (call a few times per second)."""
        now = self.now()
        for g in [g for g, p in self.players.items() if now - p["seen"] > GONE_S]:
            self.log("VSLOTS gone", g)
            self.leave(g)
        live = [g for g, p in self.players.items() if p["pos"] is not None]
        # 1. links that went too far apart
        for a in live:
            for b in list(self.links[a]):
                if b not in self.players or self.players[b]["pos"] is None:
                    self._unlink(a, b)
                    continue
                keep = KEEP_M + (CREW_VIEW_M - VIEW_M if self.players[a]["crew"] == self.players[b]["crew"] else 0.0)
                if dist(self.players[a]["pos"], self.players[b]["pos"]) > keep:
                    self._unlink(a, b)
        # 2. candidate pairs, best first
        cand = []
        for i, a in enumerate(live):
            for b in live[i + 1:]:
                if b in self.links[a]:
                    continue
                s, d = self._score(a, b)
                if d <= self._reach(a, b):
                    cand.append((s, d, a, b))
        cand.sort()
        full = self.k - 1
        for s, d, a, b in cand:
            if self.players[a]["crew"] == self.players[b]["crew"] and (self.crew_links(a) >= self.crew_cap or self.crew_links(b) >= self.crew_cap):
                continue                     # this crewmate is a HUD marker, not a puppet
            drop = []                        # a full view may give up its farthest old link for a much closer player
            ok = True
            for x in (a, b):
                if len(self.links[x]) < full:
                    continue
                far = max(self.links[x], key=lambda o: self._score(x, o)[0])
                fs, _fd = self._score(x, far)
                if now - self.links[x][far] >= DWELL_S and s < fs * SWAP_RATIO:
                    drop.append((x, far))
                else:
                    ok = False
            if not ok:                       # only swap when BOTH ends get room (never lose a link for nothing)
                continue
            for x, far in drop:
                if far in self.links[x]:
                    self._unlink(x, far)
            if len(self.links[a]) < full and len(self.links[b]) < full:
                self._link(a, b)

    # ------------------------------------------------------------ what clients and the relay ask
    def markers(self, gid):
        """Crewmates NOT in the view: [(gid, x, z)] for the HUD (where the rest of the crew is)."""
        p = self.players.get(gid)
        if not p:
            return []
        return [(o, q["pos"][0], q["pos"][1]) for o, q in self.players.items()
                if o != gid and q["crew"] == p["crew"] and q["pos"] is not None and o not in self.links.get(gid, {})]

    def view(self, gid):
        """{local slot: gid} of a player (slot 0 = itself)."""
        v = {0: gid} if gid in self.players else {}
        v.update(self.slots.get(gid, {}))
        return v

    def take_events(self, gid):
        ev, self.events[gid] = self.events.get(gid, []), []
        return ev

    def local_of(self, viewer, gid):
        if viewer == gid:
            return 0
        return next((s for s, o in self.slots.get(viewer, {}).items() if o == gid), None)

    def route(self, data):
        """A relay DATA packet [02][u32 sid][src][dst][payload] from a player of this world -> [(recipient sid, rewritten packet)].
        dst 0xFF = everybody in the sender's view. Packets to an empty local slot, or from an unknown sid, go nowhere."""
        if len(data) < 7 or data[0] != 0x02:
            return []
        sid = int.from_bytes(data[1:5], "little")
        a = self.by_sid.get(sid)
        if a is None:
            return []
        dst = data[6]
        targets = list(self.slots.get(a, {}).values()) if dst == 0xFF else [self.slots.get(a, {}).get(dst)]
        out = []
        for b in targets:
            if b is None or b not in self.players:
                continue
            src_in_b = self.local_of(b, a)
            if src_in_b is None:             # (cannot happen while links are symmetric)
                continue
            bsid = self.players[b]["sid"]
            out.append((bsid, bytes([0x02]) + bsid.to_bytes(4, "little") + bytes([src_in_b, 0]) + data[7:]))
        return out
