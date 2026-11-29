// skins.c - skin packs: wear a skin made outside the mod (a re-skinned single-player look, e.g. an Ellie outfit) in matches. Included from
// t2r-ext.c after customize.c. Tool + rules: tools/skin_pack.py (check / install), tools/skins.json (the skinnable looks), build flag
// T2R_SKIN_LOOKS (dc_data_patches: loads those looks' art into every MP map).
//
//   <exe dir>\t2r-skins\<id>.txt     the manifest skin_pack.py writes LAST ("t2rskin 1", id=, look=, file=, size=, crc=, part= lines)
//   <exe dir>\t2r-skins\<id>.psarc   the checked archive (only the look's actor packages: no skeleton / collision / animation / gore)
//   <exe dir>\t2r-skin.txt           optional: the id to wear (else the first valid pack); t2r-no-skins.txt = off
//
// What this file does: a worker thread reads the manifests and re-checks every archive's size and CRC-32 against its manifest (a pack
// changed after the check is ignored); the chosen pack's look is then worn by OUR character only: the own spawn swaps the look field for
// the spawn call (skin_spawn_field, the same mechanism as the customize looks, cz_spawn_field) and the intro spawn uses it too. The other
// players keep seeing our normal look (matches send look indices; the swap is undone right after our spawn). The look must exist in this
// build's DC data (T2R_SKIN_LOOKS): without it nothing changes.
// What it does NOT do: mount the archive. winmm's archive gate (winmm/src/engine/psarc-verify.*) flags every archive the build does not
// know, so the pack's textures need the winmm side the PR describes (the gate lets exactly the packs this file approved mount). Until that
// is in the base DLL, a pack shows the look's stock art. Not verified in game: written without a build.

#define SKIN_MAX 8
#define SKIN_LOG(...) xlog(__VA_ARGS__)
typedef struct { char id[32], look[0x28], file[64]; uint64_t size; uint32_t crc; int ok; } skin_t;
static skin_t g_skins[SKIN_MAX];
static int g_nskins, g_skin_active = -1;
static volatile LONG g_skin_state;                     // 0 not scanned, 1 scanning (worker), 2 done

static uint32_t skin_crc_update(uint32_t c, const uint8_t *p, size_t n) {
    static uint32_t tab[256];
    if (!tab[1]) for (uint32_t i = 0; i < 256; i++) { uint32_t k = i; for (int j = 0; j < 8; j++) k = (k >> 1) ^ (0xEDB88320u & (0u - (k & 1u))); tab[i] = k; }
    c = ~c;
    for (size_t i = 0; i < n; i++) c = tab[(c ^ p[i]) & 0xff] ^ (c >> 8);
    return ~c;
}
static int skin_idok(const char *s) {                  // = skin_pack.ID_RE: a-z 0-9 '-', 31 characters at most
    if (!s[0] || strlen(s) > 31) return 0;
    for (const char *p = s; *p; p++) if (!((*p >= 'a' && *p <= 'z') || (*p >= '0' && *p <= '9') || (*p == '-' && p != s))) return 0;
    return 1;
}
static int skin_dir(char *out, size_t cap) {
    char d[MAX_PATH];
    if (!GetModuleFileNameA(NULL, d, MAX_PATH)) return 0;
    char *sl = strrchr(d, 92);
    if (!sl) return 0;
    *sl = 0;
    return snprintf(out, cap, "%s\\t2r-skins", d) < (int)cap;
}
static int skin_check_archive(const char *dir, skin_t *s) {
    char p[MAX_PATH * 2];
    snprintf(p, sizeof p, "%s\\%s", dir, s->file);
    HANDLE h = CreateFileA(p, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, NULL);
    if (h == INVALID_HANDLE_VALUE) { SKIN_LOG("skins: %s - archive %s missing", s->id, s->file); return 0; }
    LARGE_INTEGER sz; uint32_t c = 0; int ok = 0;
    if (GetFileSizeEx(h, &sz) && (uint64_t)sz.QuadPart == s->size) {
        static uint8_t buf[1 << 20];
        DWORD got;
        while (ReadFile(h, buf, sizeof buf, &got, NULL) && got) c = skin_crc_update(c, buf, got);
        ok = c == s->crc;
        if (!ok) SKIN_LOG("skins: %s - archive CRC-32 %08x, manifest %08x: changed after the check, ignored", s->id, c, s->crc);
    } else SKIN_LOG("skins: %s - archive size differs from the manifest, ignored", s->id);
    CloseHandle(h);
    return ok;
}
static DWORD WINAPI skin_worker(LPVOID arg) {
    (void)arg;
    char dir[MAX_PATH], pat[MAX_PATH + 8], want[32] = "";
    if (!skin_dir(dir, sizeof dir)) { InterlockedExchange(&g_skin_state, 2); return 0; }
    { FILE *f = exe_side_open("t2r-skin.txt", "r"); if (f) { if (fgets(want, sizeof want, f)) want[strcspn(want, "\r\n ")] = 0; fclose(f); } }
    snprintf(pat, sizeof pat, "%s\\*.txt", dir);
    WIN32_FIND_DATAA fd;
    HANDLE fh = FindFirstFileA(pat, &fd);
    if (fh != INVALID_HANDLE_VALUE) {
        do {
            if (g_nskins >= SKIN_MAX) break;
            char p[MAX_PATH * 2], line[300];
            snprintf(p, sizeof p, "%s\\%s", dir, fd.cFileName);
            FILE *f = fopen(p, "r");
            if (!f) continue;
            skin_t s; memset(&s, 0, sizeof s);
            int head = 0, have = 0;
            while (fgets(line, sizeof line, f)) {
                line[strcspn(line, "\r\n")] = 0;
                if (!strcmp(line, "t2rskin 1")) { head = 1; continue; }
                char *eq = strchr(line, '=');
                if (!eq) continue;
                *eq = 0;
                const char *k = line, *v = eq + 1;
                if (!strcmp(k, "id")) snprintf(s.id, sizeof s.id, "%s", v);
                else if (!strcmp(k, "look")) snprintf(s.look, sizeof s.look, "%s", v);
                else if (!strcmp(k, "file")) snprintf(s.file, sizeof s.file, "%s", v);
                else if (!strcmp(k, "size")) s.size = strtoull(v, NULL, 10);
                else if (!strcmp(k, "crc")) { s.crc = (uint32_t)strtoul(v, NULL, 16); have = 1; }
            }
            fclose(f);
            char stem[64]; snprintf(stem, sizeof stem, "%s", fd.cFileName); stem[strcspn(stem, ".")] = 0;
            char expect[64]; snprintf(expect, sizeof expect, "%s.psarc", s.id);
            if (!head || !have || !skin_idok(s.id) || strcmp(stem, s.id) || strcmp(s.file, expect) || !s.look[0] || strlen(s.look) > 0x27) {
                SKIN_LOG("skins: %s - not a skin pack manifest (tools/skin_pack.py install writes them), ignored", fd.cFileName);
                continue;
            }
            s.ok = skin_check_archive(dir, &s);
            g_skins[g_nskins++] = s;
            SKIN_LOG("skins: pack %s (look %s, %llu bytes) %s", s.id, s.look, (unsigned long long)s.size, s.ok ? "OK" : "rejected");
        } while (FindNextFileA(fh, &fd));
        FindClose(fh);
    }
    for (int i = 0; i < g_nskins && g_skin_active < 0; i++) if (g_skins[i].ok && (!want[0] || !strcmp(want, g_skins[i].id))) g_skin_active = i;
    if (g_skin_active >= 0) SKIN_LOG("skins: wearing %s (%s) on our own character%s", g_skins[g_skin_active].id, g_skins[g_skin_active].look,
                                     want[0] ? " (t2r-skin.txt)" : "");
    else if (g_nskins) SKIN_LOG("skins: no usable pack%s", want[0] ? " with the id in t2r-skin.txt" : "");
    InterlockedExchange(&g_skin_state, 2);
    return 0;
}
static int skins_off(void) {
    static int off = -1;
    if (off < 0) { FILE *f = exe_side_open("t2r-no-skins.txt", "r"); off = f != NULL; if (f) fclose(f); }
    return off;
}
static void feature_skins(void) {                      // once: the scan runs on a worker (the CRC of a large archive takes a moment)
    if (g_skin_state || skins_off()) return;
    InterlockedExchange(&g_skin_state, 1);
    HANDLE h = CreateThread(NULL, 0, skin_worker, NULL, 0, NULL);
    if (h) CloseHandle(h); else InterlockedExchange(&g_skin_state, 2);
}
// the look we wear, or 0 (no pack, still scanning, off, or the look is not in this build's DC data: T2R_SKIN_LOOKS)
static int skin_own_look(char out[0x28]) {
    if (g_skin_state != 2 || g_skin_active < 0 || skins_off()) return 0;
    const char *lk = g_skins[g_skin_active].look;
    static int known = -1;
    if (known < 0) {
        known = dc_look_exists(lk) == 1;
        if (!known) SKIN_LOG("skins: look %s is not in this build's DC data (build with T2R_SKIN_LOOKS=%s) - our normal look stays", lk, lk);
    }
    if (!known) return 0;
    memset(out, 0, 0x28);
    snprintf(out, 0x28, "%s", lk);
    return 1;
}
// own spawn (own_respawn_hook): the look field holds the skin's look while the spawn runs; saved -> restored by the caller, so our peer
// record (what winmm tells the others) keeps our normal look
static int skin_spawn_field(char *fld, char saved[0x28]) {
    char lk[0x28];
    if (!fld || !skin_own_look(lk)) return 0;
    memcpy(saved, fld, 0x28);
    memcpy(fld, lk, 0x28);
    static int logged;
    if (LOGCAP(logged, 3)) SKIN_LOG("skins: own spawn as %s (was %.39s)", lk, saved);
    return 1;
}
