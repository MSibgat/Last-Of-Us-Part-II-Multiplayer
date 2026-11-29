"""Skin packs: wear a skin made outside the mod (a re-skinned single-player look, e.g. an Ellie outfit from a modding site) in matches.

Why a pack and not "drop the archive in the game folder": winmm's archive gate (winmm/src/engine/psarc-verify.*) flags every archive the
build does not know, on purpose: an extra archive could replace walls, sounds or other players' models and give an edge. A skin pack is an
outside archive the mod has CHECKED to be harmless:

  * it may hold only actor packages (actor97/<actor>.pak) of ONE single-player look listed in tools/skins.json: looks no multiplayer pool
    uses, minus skeletons, collision, animation and gore (hit boxes, movement and kill feedback stay stock);
  * every entry of its table must be a listed file (a PSARC finds files by the MD5 of their path: an entry no manifest path explains could
    be anything, so it fails the check);
  * the pack's look is worn by YOUR character only, on your screen only (tools/ext/skins.c swaps it in for your own spawn, the way the
    customize looks are; the others keep seeing your normal look: matches send look indices, not names).

  python tools/skin_pack.py check   <skin.psarc> <look>             # what is inside, and whether it may be a pack for <look>
  python tools/skin_pack.py install <skin.psarc> <look> <game dir> [--id NAME]
                                                                   # -> <game dir>/t2r-skins/<id>.psarc + <id>.txt (the manifest the ext reads)
  python tools/skin_pack.py list    <game dir>
  python tools/skin_pack.py remove  <game dir> <id>
  python tools/skin_pack.py looks   [filter]                       # the skinnable looks

Manifest (<id>.txt, text so the ext reads it without a parser):
    t2rskin 1
    id=<id>
    look=<look>
    file=<id>.psarc
    size=<bytes>
    crc=<CRC-32 hex of the archive>
    part=<path>\t<size>            (one per file)
The ext re-checks the size and the CRC-32 of the archive against the manifest before it uses a pack. Loading the archive itself needs the
winmm side (the gate must let exactly these checked packs mount): see the Expedition PR for the change the maintainers port into the base
DLL (winmm.dll is not built from winmm/src).

Archives: the game's DSAR-wrapped PSARC (build/pc/main/*.psarc layout, tools/dsar_list.py) or a plain PSARC; zlib or stored blocks, LZ4 DSAR
chunks (needs the lz4 package, as dsar_list.py). Pure checks, no game files are touched except under <game dir>/t2r-skins.
"""
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.path.join(HERE, "skins.json")
SKIN_DIR = "t2r-skins"
MAX_PACKS = 8
DENY = re.compile(r"(^anim-|^gore-|-skel$|-skel-|collision|^base-)")      # = tools/skins.json rules
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")


def load_registry(path=REGISTRY):
    with open(path, encoding="utf-8") as f:
        return json.load(f)["looks"]


def allowed_paths(look, looks):
    return {"actor97/%s.pak" % a for a in looks.get(look, []) if not DENY.search(a)}


# ------------------------------------------------------------------ archive reading
class _Reader:
    """Decompressed view of an archive: DSAR (0x28 header, 0x20 entries {u64 off, u32 usize, u32 csize}) or a plain PSAR file."""

    def __init__(self, path):
        self.f = open(path, "rb")
        head = self.f.read(4)
        self.dsar = head == b"DSAR"
        self.ent, self.ustart = [], []
        if self.dsar:
            self.f.seek(0)
            h = self.f.read(0x28)
            _m, _v, n, _ds, _tot = struct.unpack_from("<4sIIIQ", h, 0)
            if n > 1 << 20:
                raise ValueError("DSAR entry count %d" % n)
            d = self.f.read(n * 0x20)
            u = 0
            for i in range(n):
                off, usz, csz = struct.unpack_from("<QII", d, i * 0x20)
                self.ent.append((off, usz, csz))
                self.ustart.append(u)
                u += usz
        self.cache = {}

    def close(self):
        self.f.close()

    def _chunk(self, i):
        c = self.cache.get(i)
        if c is None:
            off, usz, csz = self.ent[i]
            self.f.seek(off)
            blk = self.f.read(csz)
            if csz == 0:
                c = b"\0" * usz
            elif csz == usz:
                c = blk
            else:
                import lz4.block                       # (only for compressed DSAR chunks, like tools/dsar_list.py)
                c = lz4.block.decompress(blk, uncompressed_size=usz)
            self.cache[i] = c
        return c

    def read(self, pos, n):
        if not self.dsar:
            self.f.seek(pos)
            return self.f.read(n)
        import bisect
        out = bytearray()
        i = bisect.bisect_right(self.ustart, pos) - 1
        while len(out) < n and 0 <= i < len(self.ent):
            c = self._chunk(i)
            a = pos + len(out) - self.ustart[i]
            out += c[a:a + n - len(out)]
            i += 1
        return bytes(out)


def _entry(rd, toc, bsizes, bsize, i):
    bi, usz, off = toc[i]
    out = bytearray()
    while len(out) < usz:
        cs = bsizes[bi] if bi < len(bsizes) and bsizes[bi] else bsize
        blk = rd.read(off, cs)
        want = min(bsize, usz - len(out))
        out += blk if cs == want else zlib.decompress(blk)
        off += cs
        bi += 1
    return bytes(out)


def read_archive(path):
    """-> (files [(path, size)], problems [str]). A table entry no manifest path explains is a problem (a hidden file)."""
    rd = _Reader(path)
    try:
        hdr = rd.read(0, 32)
        if len(hdr) < 32:
            return [], ["not an archive (too short)"]
        magic, _vmaj, _vmin, comp, toc_len, esz, n, bsize, _flags = struct.unpack(">4sHH4sIIIII", hdr)
        if magic != b"PSAR":
            return [], ["not a PSARC archive (no PSAR header%s)" % (" inside the DSAR wrapper" if rd.dsar else "")]
        if comp not in (b"zlib", b"\0\0\0\0") or esz != 30 or n < 1 or toc_len < 32 + n * 30:
            return [], ["unsupported PSARC (compression %r, entry size %d)" % (comp, esz)]
        raw = rd.read(0, toc_len)
        toc = [(int.from_bytes(raw[32 + i * 30 + 16:32 + i * 30 + 20], "big"), int.from_bytes(raw[32 + i * 30 + 20:32 + i * 30 + 25], "big"),
                int.from_bytes(raw[32 + i * 30 + 25:32 + i * 30 + 30], "big")) for i in range(n)]
        bt = 32 + n * 30
        bsizes = struct.unpack_from(">%dH" % ((toc_len - bt) // 2), raw, bt)
        man = _entry(rd, toc, bsizes, bsize, 0).decode("utf-8", "replace")
        paths = [p for p in re.split(r"[\0\n]", man) if p]
        by_md5 = {}
        for p in paths:
            for form in (p, p.lower(), "/" + p.lstrip("/"), p.lstrip("/")):
                by_md5.setdefault(hashlib.md5(form.encode()).digest(), p)
        files, problems, seen = [], [], set()
        for i in range(1, n):
            md5 = raw[32 + i * 30:32 + i * 30 + 16]
            p = by_md5.get(md5)
            if p is None:
                problems.append("table entry %d (%s) is not in the manifest - a hidden file" % (i, md5.hex()))
                continue
            seen.add(p)
            files.append((p.lstrip("/").lower(), toc[i][1]))
        for p in paths:
            if p not in seen:
                problems.append("manifest path %s has no table entry" % p)
        return files, problems
    finally:
        rd.close()


def check(path, look, looks=None):
    """-> (ok, files, problems) for using `path` as a skin pack of `look`."""
    looks = looks if looks is not None else load_registry()
    if look not in looks:
        return False, [], ["%s is not a skinnable look (tools/skins.json)" % look]
    files, problems = read_archive(path)
    allow = allowed_paths(look, looks)
    for p, _s in files:
        if p not in allow:
            why = "a skeleton / collision / animation / gore actor" if p.startswith("actor97/") and DENY.search(p[8:-4]) else \
                  "not an actor package of %s" % look
            problems.append("%s: %s" % (p, why))
    if not files and not problems:
        problems.append("the archive holds no files")
    return not problems, files, problems


def crc32_file(path):
    c = 0
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            c = zlib.crc32(blk, c)
    return c & 0xFFFFFFFF


def manifest_text(pid, look, size, crc, files):
    lines = ["t2rskin 1", "id=" + pid, "look=" + look, "file=%s.psarc" % pid, "size=%d" % size, "crc=%08x" % crc]
    lines += ["part=%s\t%d" % (p, s) for p, s in files]
    return "\n".join(lines) + "\n"


def install(path, look, game_dir, pid=None, looks=None):
    ok, files, problems = check(path, look, looks)
    if not ok:
        raise SystemExit("not installed:\n  " + "\n  ".join(problems))
    pid = pid or re.sub(r"[^a-z0-9-]+", "-", os.path.splitext(os.path.basename(path))[0].lower()).strip("-")[:31] or look
    if not ID_RE.match(pid):
        raise SystemExit("bad pack id %r (a-z, 0-9, '-', 31 characters at most)" % pid)
    d = os.path.join(game_dir, SKIN_DIR)
    os.makedirs(d, exist_ok=True)
    others = [x for x in os.listdir(d) if x.endswith(".txt") and x != pid + ".txt"]
    if len(others) >= MAX_PACKS:
        raise SystemExit("%d skin packs installed already (the ext reads %d)" % (len(others), MAX_PACKS))
    dst = os.path.join(d, pid + ".psarc")
    shutil.copyfile(path, dst)
    size, crc = os.path.getsize(dst), crc32_file(dst)
    with open(os.path.join(d, pid + ".txt"), "w", encoding="utf-8", newline="\n") as f:     # the manifest LAST: the ext ignores a pack without it
        f.write(manifest_text(pid, look, size, crc, files))
    return pid, dst


def installed(game_dir):
    d = os.path.join(game_dir, SKIN_DIR)
    out = []
    for x in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if x.endswith(".txt"):
            kv = {}
            with open(os.path.join(d, x), encoding="utf-8") as f:
                for ln in f:
                    if "=" in ln and not ln.startswith("part="):
                        k, v = ln.rstrip("\n").split("=", 1)
                        kv[k] = v
            out.append(kv)
    return out


def remove(game_dir, pid):
    d = os.path.join(game_dir, SKIN_DIR)
    for ext in (".txt", ".psarc"):                    # the manifest FIRST: a half-removed pack is never read
        p = os.path.join(d, pid + ext)
        if os.path.exists(p):
            os.remove(p)


def main(argv):
    if len(argv) >= 3 and argv[0] == "check":
        ok, files, problems = check(argv[1], argv[2])
        for p, s in files:
            print("  %-60s %10d" % (p, s))
        print("OK: can be a skin pack of %s" % argv[2] if ok else "NOT a skin pack:\n  " + "\n  ".join(problems))
        return 0 if ok else 1
    if len(argv) >= 4 and argv[0] == "install":
        pid = argv[argv.index("--id") + 1] if "--id" in argv else None
        pid, dst = install(argv[1], argv[2], argv[3], pid)
        print("installed %s -> %s" % (pid, dst))
        return 0
    if len(argv) >= 2 and argv[0] == "list":
        for kv in installed(argv[1]):
            print("%-24s %-32s %s bytes" % (kv.get("id"), kv.get("look"), kv.get("size")))
        return 0
    if len(argv) >= 3 and argv[0] == "remove":
        remove(argv[1], argv[2])
        return 0
    if argv and argv[0] == "looks":
        for k in sorted(load_registry()):
            if len(argv) < 2 or argv[1] in k:
                print(k)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
