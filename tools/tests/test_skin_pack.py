"""Offline tests for skin packs (tools/skin_pack.py, tools/skins.json): the registry rules, reading plain and DSAR-wrapped PSARC archives,
the checks (only the look's actor packages; skeleton / collision / animation / gore refused; hidden table entries refused; other looks'
parts refused; not an archive), install / list / remove and the manifest the ext reads. Archives are built here (stored blocks, no game
files). Run: python tools/tests/test_skin_pack.py"""
import hashlib
import os
import shutil
import struct
import sys
import tempfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import skin_pack as sp  # noqa: E402

FAILS = []


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def psarc(files, hidden=(), sep="\n", zip_manifest=False):
    """A plain PSARC: entry 0 = the manifest; `hidden` = extra entries no manifest path names."""
    names = [p for p, _ in files]
    man = sep.join(names).encode()
    blobs = [man] + [d for _, d in files] + [d for _, d in hidden]
    md5s = [b"\0" * 16] + [hashlib.md5(p.encode()).digest() for p in names] + [hashlib.md5(p.encode()).digest() for p, _ in hidden]
    n = len(blobs)
    bsize = 65536
    stored = [zlib.compress(man) if zip_manifest else man] + blobs[1:]
    toc_len = 32 + n * 30 + 2 * n
    off = toc_len
    toc = b""
    bs = []
    for i, b in enumerate(blobs):
        toc += md5s[i] + struct.pack(">I", i) + len(b).to_bytes(5, "big") + off.to_bytes(5, "big")
        bs.append(len(stored[i]) if len(stored[i]) != bsize else 0)
        off += len(stored[i])
    hdr = struct.pack(">4sHH4sIIIII", b"PSAR", 1, 4, b"zlib", toc_len, 30, n, bsize, 0)
    return hdr + toc + struct.pack(">%dH" % n, *bs) + b"".join(stored)


def dsar(payload, chunk=4096):
    """Wrap bytes in a DSAR container with stored chunks (csize == usize)."""
    parts = [payload[i:i + chunk] for i in range(0, len(payload), chunk)]
    n = len(parts)
    data_start = 0x28 + n * 0x20
    ent, off = b"", data_start
    for p in parts:
        ent += struct.pack("<QII", off, len(p), len(p)) + b"\0" * 16
        off += len(p)
    return struct.pack("<4sIIIQ", b"DSAR", 0x10002, n, data_start, len(payload)) + b"\0" * 16 + ent + b"".join(parts)


tmp = tempfile.mkdtemp()


def write(name, data):
    p = os.path.join(tmp, name)
    with open(p, "wb") as f:
        f.write(data)
    return p


# ------------------------------------------------------------------ the registry
looks = sp.load_registry()
check(len(looks) > 10 and all(k.startswith("ellie") for k in looks), "skins.json: Ellie's single-player looks to start with")
bad = [(k, p) for k in looks for p in sp.allowed_paths(k, looks) if sp.DENY.search(p[8:-4])]
check(not bad, "no skeleton / collision / animation / gore actor is ever skinnable %s" % bad[:3])
check(any(a.endswith("-skel") for v in looks.values() for a in v), "skins.json keeps the full actor lists (the build loads skeletons too)")
check(all(not k.startswith(("scar-", "wlf-", "militia-", "runner", "clicker")) for k in looks), "skins.json: no multiplayer pool look")
LOOK = "ellie-santabarbara" if "ellie-santabarbara" in looks else sorted(looks)[0]
acts = [a for a in looks[LOOK] if not sp.DENY.search(a)]
good = [("actor97/%s.pak" % a, b"pak-" + a.encode() * 3) for a in acts[:3]]

# ------------------------------------------------------------------ reading
files, probs = sp.read_archive(write("plain.psarc", psarc(good)))
check(not probs and [p for p, _ in files] == [p for p, _ in good], "a plain PSARC: every file listed")
check([s for _, s in files] == [len(d) for _, d in good], "... with its size")
files, probs = sp.read_archive(write("wrapped.psarc", dsar(psarc(good), chunk=200)))
check(not probs and len(files) == len(good), "a DSAR-wrapped PSARC (the game's layout, chunk boundaries inside the table)")
files, probs = sp.read_archive(write("nul.psarc", psarc(good, sep="\0", zip_manifest=True)))
check(not probs and len(files) == len(good), "NUL-separated, zlib-compressed manifest")
files, probs = sp.read_archive(write("junk.bin", b"hello" * 20))
check(probs and "not a PSARC" in probs[0], "not an archive -> a problem, no crash")
files, probs = sp.read_archive(write("hidden.psarc", psarc(good, hidden=[("levels/wall.pak", b"x" * 40)])))
check(any("hidden file" in p for p in probs), "a table entry the manifest does not name = a hidden file -> refused")

# ------------------------------------------------------------------ the checks
ok, files, probs = sp.check(os.path.join(tmp, "wrapped.psarc"), LOOK, looks)
check(ok, "the look's own actor packages: a valid skin pack of %s" % LOOK)
ok, _f, probs = sp.check(write("wall.psarc", psarc(good + [("levels/seattle/wall.pak", b"w")])), LOOK, looks)
check(not ok and any("wall.pak" in p for p in probs), "any other file (a level pak) -> refused")
skel = next((a for k, v in __import__("json").load(open(sp.REGISTRY))["looks"].items() for a in v if a.endswith("-skel")), "ellie-skel")
ok, _f, probs = sp.check(write("skel.psarc", psarc(good + [("actor97/ellie-skel.pak", b"s")])), LOOK, looks)
check(not ok and any("skeleton" in p for p in probs), "a skeleton actor -> refused (hit boxes stay stock)")
ok, _f, probs = sp.check(write("anim.psarc", psarc(good + [("actor97/anim-ellie-player-movement-combat.pak", b"a")])), LOOK, looks)
check(not ok and any("animation" in p for p in probs), "an animation actor -> refused")
other = next(k for k in looks if k != LOOK and {a for a in looks[k] if not sp.DENY.search(a)} - set(looks[LOOK]))
foreign = sorted({a for a in looks[other] if not sp.DENY.search(a)} - set(looks[LOOK]))[0]
ok, _f, probs = sp.check(write("other.psarc", psarc(good + [("actor97/%s.pak" % foreign, b"o")])), LOOK, looks)
check(not ok, "another look's part in a pack for %s -> refused" % LOOK)
ok, _f, probs = sp.check(os.path.join(tmp, "wrapped.psarc"), "scar-male-13", looks)
check(not ok and "not a skinnable look" in probs[0], "a multiplayer look cannot be skinned")
ok, _f, probs = sp.check(write("empty.psarc", psarc([])), LOOK, looks)
check(not ok, "an empty archive is not a pack")

# ------------------------------------------------------------------ install / list / remove
game = os.path.join(tmp, "game")
os.makedirs(game)
pid, dst = sp.install(os.path.join(tmp, "wrapped.psarc"), LOOK, game, "my-ellie", looks)
man = open(os.path.join(game, "t2r-skins", "my-ellie.txt"), encoding="utf-8").read().splitlines()
check(man[0] == "t2rskin 1" and "look=" + LOOK in man and "file=my-ellie.psarc" in man, "install: the manifest header the ext reads")
check("size=%d" % os.path.getsize(dst) in man and "crc=%08x" % sp.crc32_file(dst) in man, "install: size and CRC-32 of the copied archive")
check(sum(1 for ln in man if ln.startswith("part=")) == len(good), "install: one part= line per file")
check([kv["id"] for kv in sp.installed(game)] == ["my-ellie"], "list: the installed pack")
try:
    sp.install(os.path.join(tmp, "wall.psarc"), LOOK, game, "bad", looks)
    check(False, "install refuses a pack that fails the check")
except SystemExit as e:
    check("not installed" in str(e) and not os.path.exists(os.path.join(game, "t2r-skins", "bad.txt")), "install refuses a pack that fails the check")
try:
    sp.install(os.path.join(tmp, "wrapped.psarc"), LOOK, game, "Bad Name!", looks)
    check(False, "install refuses a bad id")
except SystemExit:
    check(True, "install refuses a bad id")
sp.remove(game, "my-ellie")
check(sp.installed(game) == [] and not os.path.exists(dst), "remove: manifest and archive gone")
check(sp.main(["check", os.path.join(tmp, "wrapped.psarc"), LOOK]) == 0 and sp.main(["check", os.path.join(tmp, "wall.psarc"), LOOK]) == 1,
      "the check command's exit code")

shutil.rmtree(tmp, ignore_errors=True)
print()
print("%d failed" % len(FAILS) if FAILS else "all passed")
sys.exit(1 if FAILS else 0)
