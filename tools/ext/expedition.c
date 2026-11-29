// expedition.c - EXPEDITION (Seattle, Day One) for t2r-ext: a supply run into downtown Seattle, not a battle royale with a closing circle.
// Included from t2r-ext.c after infected.c. Server side: tools/expedition.py (op 0xA4 / 0xA5), which holds the whole design; in short:
//   * crews of 2-3 (same clan side together) go in at noon; the run ends at dark (in-world 12:00 -> 21:00);
//   * the city is the pressure: the light fails and the infected get bolder, noise draws them (a horde past a heat line), exits (a ride home)
//     open one after another and each waits only so long; holding one for EXTRACT_SECS gets you out with your pack;
//   * caches (street finds, building stashes, FEDRA lockers in the spores) fill a pack of PACK_MAX supplies; a killed player's pack lies in the
//     street for anybody; still inside at dark = lost with the pack;
//   * crews rank by what they carried out, and that is the clan's supplies for the day (daemon exp_bottles -> clan.apply_match bottles=).
//
// Who does what here:
//  - every client: polls the server (~1 s), reports its own death, its loot, its exit holds, its noise and its filters; spawns the cache and
//    pack pickups near it (the server's cache= amounts decide what is left; first report wins on the server); draws the HUD; spore damage;
//  - the HOST: runs the infected through infected.c (this file mirrors the server's want= / nid= into g_in and receives infected.c's spawn /
//    kill reports, exp_owns()), spawning near the hottest district when there is one; holds every respawn; keeps winmm's clock and pools
//    from ending the match; calls the match end when the server says the run is over.
// Map data: t2r-expedition.txt next to the exe, written by the seattle-hub spawns pass (tools/maps/sp_maps.json "todo"):
//     district <index> <x0> <z0> <x1> <z1>       a box of a district (several per district allowed), indices = expedition.py DISTRICTS
//     exit <index> <x> <y> <z> <radius>          an exit's area, indices = expedition.py EXITS
//     cache <index> <x> <y> <z>                  a cache's pickup point, indices 0 .. T2R_EXP_CACHES - 1
//     spores <x> <y> <z> <radius>                a spore-filled volume (the FEDRA lockers lie in these)
// Without the file the mode still talks to the server but nothing can be looted or held: the log says so once.
// Peer msg MSG_EXP_DROP 0xB3 (ours, from the dead player): [u16 drop id][u8 supplies][f32 x y z] = where its pack fell.
// Not verified in game: written without a build (dcnames.h and the generated headers are private). Switch: t2r-no-expedition.txt = off.

#define MSG_EXP_DROP 0xB3
#define EXP_NDIST 9
#define EXP_NEXIT 4
#define EXP_MAX_CACHE 64
#define EXP_MAX_BOX 64
#define EXP_MAX_SPORE 32
#define EXP_MAX_PICK 96
#define EXP_SPAWN_M 70.0f             // pickups exist only within this distance of us (streamed in / out)
#define EXP_DESPAWN_M 90.0f
#define EXP_SPORE_HP 8.0f             // health lost per second in the spores without air
#define EXP_DROP_BASE 0x400

static const char *const EXP_EXIT_NAME[EXP_NEXIT] = {"THE TRUCK UNDER THE FREEWAY", "THE BOAT AT THE WATERFRONT", "THE TUNNEL SOUTH", "THE COURTHOUSE ROOF"};
static const char *const EXP_LIGHT[4] = {"NOON", "AFTERNOON", "DUSK", "DARK"};

typedef struct {
    int ok, on, phase, light, left, drop_in, me, pack, packmax, filters, fsecs, banked, mydrop_id, mydrop_amt;
    int exits[EXP_NEXIT], nexit, closes, hold, extract, ncache, cache[EXP_MAX_CACHE], ctier[EXP_MAX_CACHE];
    int nsq, sq[T2R_MAX_PEERS], mysq, rank, inside, alive, cap, want[5], nid, hot, horde, result, ended;
    char time[8];
} exp_t;                                            // phase 0 pre, 1 day, 2 over; me 0 in, 1 dead, 2 out, 3 lost, 4 gone, 5 late; light 0..3
static exp_t g_ex;
static int g_no_exp = -1;
static volatile LONG g_ex_busy, g_ex_have;
static uint8_t g_ex_req[64 + 1 + 2 + 3];
static int g_ex_req_len;
static char g_ex_rep[1536];
static struct { uint8_t sub, a[3], n; uint16_t seq; } g_ex_q[32];
static int g_ex_qn, g_ex_tries, g_ex_fail, g_ex_end_sent;
static uint16_t g_ex_seq;
static uint64_t g_ex_live_frame;
static int g_ex_in_spores, g_ex_filter_left;           // for the HUD line (feature_expedition -> feature_expedition_draw)

// map data (t2r-expedition.txt)
static struct { int d; float x0, z0, x1, z1; } g_ex_box[EXP_MAX_BOX];
static struct { int on; float p[3], r; } g_ex_exit[EXP_NEXIT];
static struct { int on; float p[3]; } g_ex_cache[EXP_MAX_CACHE];
static struct { float p[3], r; } g_ex_spore[EXP_MAX_SPORE];
static int g_ex_nbox, g_ex_nspore, g_ex_data = -1;

// pickups standing on this client: caches (id < EXP_DROP_BASE) and dropped packs
enum { XP_FREE, XP_WANT, XP_UP, XP_TAKEN };
static struct { int st, amt; uint16_t id; float pos[3]; uint64_t h, bag, up_ms, taken_ms; __attribute__((aligned(16))) float p4[4]; } g_xp[EXP_MAX_PICK];

static void exp_data_load(void) {
    if (g_ex_data >= 0) return;
    g_ex_data = 0;
    FILE *f = exe_side_open("t2r-expedition.txt", "r");
    if (!f) { xlog("expedition: no t2r-expedition.txt (the hub's districts / exits / caches) - nothing can be looted or held this match"); return; }
    char line[160];
    int nc = 0, ne = 0;
    while (fgets(line, sizeof line, f)) {
        int i; float a, b, c, d;
        if (sscanf(line, "district %d %f %f %f %f", &i, &a, &b, &c, &d) == 5 && i >= 0 && i < EXP_NDIST && g_ex_nbox < EXP_MAX_BOX) {
            g_ex_box[g_ex_nbox].d = i; g_ex_box[g_ex_nbox].x0 = a < c ? a : c; g_ex_box[g_ex_nbox].x1 = a < c ? c : a;
            g_ex_box[g_ex_nbox].z0 = b < d ? b : d; g_ex_box[g_ex_nbox].z1 = b < d ? d : b; g_ex_nbox++;
        } else if (sscanf(line, "exit %d %f %f %f %f", &i, &a, &b, &c, &d) == 5 && i >= 0 && i < EXP_NEXIT) {
            g_ex_exit[i].on = 1; g_ex_exit[i].p[0] = a; g_ex_exit[i].p[1] = b; g_ex_exit[i].p[2] = c; g_ex_exit[i].r = d > 1.0f ? d : 6.0f; ne++;
        } else if (sscanf(line, "cache %d %f %f %f", &i, &a, &b, &c) == 4 && i >= 0 && i < EXP_MAX_CACHE) {
            g_ex_cache[i].on = 1; g_ex_cache[i].p[0] = a; g_ex_cache[i].p[1] = b; g_ex_cache[i].p[2] = c; nc++;
        } else if (sscanf(line, "spores %f %f %f %f", &a, &b, &c, &d) == 4 && g_ex_nspore < EXP_MAX_SPORE) {
            g_ex_spore[g_ex_nspore].p[0] = a; g_ex_spore[g_ex_nspore].p[1] = b; g_ex_spore[g_ex_nspore].p[2] = c; g_ex_spore[g_ex_nspore].r = d; g_ex_nspore++;
        }
    }
    fclose(f);
    g_ex_data = 1;
    xlog("expedition: map data - %d district boxes, %d exits, %d caches, %d spore volumes", g_ex_nbox, ne, nc, g_ex_nspore);
}
static int exp_district(const float *p) {
    for (int i = 0; i < g_ex_nbox; i++)
        if (p[0] >= g_ex_box[i].x0 && p[0] <= g_ex_box[i].x1 && p[2] >= g_ex_box[i].z0 && p[2] <= g_ex_box[i].z1) return g_ex_box[i].d;
    return -1;
}
static float exp_d2(const float *a, const float *b) { float dx = a[0] - b[0], dz = a[2] - b[2]; return dx * dx + dz * dz; }

// ---------------------------------------------------------------- server link (op 0xA4 / 0xA5), same shape as infected.c
static DWORD WINAPI ex_worker(LPVOID arg) {
    (void)arg;
    HMODULE ws = LoadLibraryA("ws2_32.dll");
    t2r_sin a;
    t2r_net net;
    LONG res = 2;
    if (ws && hm_server(&a) && t2r_net_load(&net, ws)) {
        uint8_t frame[3 + sizeof g_ex_req];
        int n = g_ex_req_len + 1;
        frame[0] = (uint8_t)n; frame[1] = 0; frame[2] = 0xA4;
        memcpy(frame + 3, g_ex_req, g_ex_req_len);
        char rep[sizeof g_ex_rep + 4];
        int got = t2r_rpc(&net, &a, frame, n + 2, rep, (int)sizeof rep - 1, 2000, 2000, 2000, NULL);
        int ln = got >= 3 ? (rep[0] & 0xff) + ((rep[1] & 0xff) << 8) : 0;
        if (ln >= 1 && got >= ln + 2 && (uint8_t)rep[2] == 0xA5 && ln < (int)sizeof g_ex_rep) {
            memcpy(g_ex_rep, rep + 3, ln - 1);
            g_ex_rep[ln - 1] = 0;
            res = 1;
            srv_mark_alive();
        }
    }
    InterlockedExchange(&g_ex_have, res);
    InterlockedExchange(&g_ex_busy, 0);
    return 0;
}
static int ex_ask(uint8_t sub, uint16_t seq, const uint8_t *args, int nargs) {
    static char tok[65];
    if (!tok[0] && !clan_token(tok)) { tok[0] = 0; return 0; }
    if (g_ex_have || InterlockedCompareExchange(&g_ex_busy, 1, 0)) return 0;
    memcpy(g_ex_req, tok, 64);
    g_ex_req[64] = sub;
    g_ex_req[65] = (uint8_t)seq; g_ex_req[66] = (uint8_t)(seq >> 8);
    for (int i = 0; i < 3; i++) g_ex_req[67 + i] = i < nargs ? args[i] : 0;
    g_ex_req_len = 67 + nargs;
    HANDLE h = CreateThread(NULL, 0, ex_worker, NULL, 0, NULL);
    if (!h) { InterlockedExchange(&g_ex_busy, 0); return 0; }
    CloseHandle(h);
    return 1;
}
static void ex_event(uint8_t sub, int n, uint8_t a0, uint8_t a1, uint8_t a2) {
    if (g_ex_qn >= (int)(sizeof g_ex_q / sizeof g_ex_q[0])) { static int nf; if (LOGCAP(nf, 5)) xlog("expedition: event queue full - sub %u dropped", sub); return; }
    if (!++g_ex_seq) g_ex_seq = 1;
    g_ex_q[g_ex_qn].sub = sub; g_ex_q[g_ex_qn].n = (uint8_t)n;
    g_ex_q[g_ex_qn].a[0] = a0; g_ex_q[g_ex_qn].a[1] = a1; g_ex_q[g_ex_qn].a[2] = a2; g_ex_q[g_ex_qn].seq = g_ex_seq;
    g_ex_qn++;
}
static int ex_state_of(const char *v) {
    static const char *const S[] = {"in", "dead", "out", "lost", "gone", "late"};
    for (int i = 0; i < 6; i++) if (!strcmp(v, S[i])) return i;
    return 5;
}
static void ex_parse(const char *t, exp_t *m) {
    char k[16], v[160];
    int n;
    memset(m, 0, sizeof *m);
    m->mysq = -1; m->hot = -1;
    while (sscanf(t, " %15[^= ]=%159s%n", k, v, &n) == 2) {
        int x = atoi(v);
        if (!strcmp(k, "on")) m->on = x;
        else if (!strcmp(k, "phase")) m->phase = !strcmp(v, "day") ? 1 : !strcmp(v, "over") ? 2 : 0;
        else if (!strcmp(k, "light")) { m->light = 0; for (int i = 0; i < 4; i++) if (!_stricmp(v, EXP_LIGHT[i])) m->light = i; }
        else if (!strcmp(k, "time")) snprintf(m->time, sizeof m->time, "%s", v);
        else if (!strcmp(k, "left")) m->left = x;
        else if (!strcmp(k, "drop_in")) m->drop_in = x;
        else if (!strcmp(k, "me")) m->me = ex_state_of(v);
        else if (!strcmp(k, "pack")) m->pack = x;
        else if (!strcmp(k, "packmax")) m->packmax = x;
        else if (!strcmp(k, "filters")) m->filters = x;
        else if (!strcmp(k, "fsecs")) m->fsecs = x;
        else if (!strcmp(k, "banked")) m->banked = x;
        else if (!strcmp(k, "mydrop")) { if (sscanf(v, "%d:%d", &m->mydrop_id, &m->mydrop_amt) != 2) m->mydrop_id = m->mydrop_amt = 0; }
        else if (!strcmp(k, "exits")) { for (int i = 0; i < EXP_NEXIT && v[i]; i++) m->exits[i] = v[i] - '0'; }
        else if (!strcmp(k, "nexit")) m->nexit = x;
        else if (!strcmp(k, "closes")) m->closes = x;
        else if (!strcmp(k, "hold")) m->hold = x;
        else if (!strcmp(k, "extract")) m->extract = x;
        else if (!strcmp(k, "cache")) { int i = 0; for (; i < EXP_MAX_CACHE && v[i]; i++) m->cache[i] = v[i] - '0'; m->ncache = i; }
        else if (!strcmp(k, "ctier")) { for (int i = 0; i < EXP_MAX_CACHE && v[i]; i++) m->ctier[i] = v[i] - '0'; }
        else if (!strcmp(k, "sq")) { int i = 0; for (; i < T2R_MAX_PEERS && v[i]; i++) m->sq[i] = v[i] == '-' ? -1 : v[i] - '0'; m->nsq = i; }
        else if (!strcmp(k, "mysq")) m->mysq = x;
        else if (!strcmp(k, "rank")) m->rank = x;
        else if (!strcmp(k, "inside")) m->inside = x;
        else if (!strcmp(k, "alive")) m->alive = x;
        else if (!strcmp(k, "cap")) m->cap = x;
        else if (!strcmp(k, "want")) sscanf(v, "%d,%d,%d,%d,%d", &m->want[0], &m->want[1], &m->want[2], &m->want[3], &m->want[4]);
        else if (!strcmp(k, "nid")) m->nid = x;
        else if (!strcmp(k, "hot")) m->hot = x;
        else if (!strcmp(k, "horde")) m->horde = x;
        else if (!strcmp(k, "result")) m->result = !strcmp(v, "over");
        else if (!strcmp(k, "ended")) m->ended = x;
        t += n;
    }
    m->ok = 1;
}

// ---------------------------------------------------------------- the hooks other files call
static int exp_live(void) {
    if (g_no_exp < 0) { FILE *f = exe_side_open("t2r-no-expedition.txt", "r"); g_no_exp = f != NULL; if (f) fclose(f); }
    return !g_no_exp && g_ex.ok && g_ex.on && match_substate() == 6;
}
static int exp_owns(void) { return exp_live(); }                                 // infected.c: the infected belong to this mode's server ledger
static int exp_hold_respawn(void) { return exp_live() && !g_ex_end_sent; }       // no respawns in an expedition (downed + revive only)
static int exp_crewmate(uint32_t slot, uint32_t me, int *known) {                // is_teammate: the server's crews, not winmm's two teams
    *known = 0;
    if (!exp_live() || slot >= (uint32_t)g_ex.nsq || me >= (uint32_t)g_ex.nsq) return 0;
    *known = 1;
    return g_ex.sq[me] >= 0 && g_ex.sq[slot] == g_ex.sq[me];
}
static void exp_inf_event(uint8_t sub, uint8_t a0, uint8_t a1, uint8_t a2) {     // infected.c's sub 2 spawned / 3 killed -> our subs 5 / 6
    if (sub == 2) ex_event(5, 3, a0, a1, a2);
    else if (sub == 3) ex_event(6, 2, a0, a1, 0);
}
// HOST: spawn near the hottest district (a spawn point inside it, still INF_MIN_SPAWN_M from every living player), else infected.c's own pick
static int exp_pick(float pos[3], float *yaw, uint8_t *target) {
    if (g_ex.hot < 0 || g_ex.hot >= EXP_NDIST) return inf_pick(pos, yaw, target);
    spawners_refresh();
    float pp[T2R_MAX_PEERS][3]; uint8_t ps[T2R_MAX_PEERS]; int np = 0;
    for (uint32_t s = 0; s < T2R_MAX_PEERS; s++) { float w[8]; if (spn_slot(s, w) == 1) { memcpy(pp[np], w, 12); ps[np++] = (uint8_t)s; } }
    if (!np) return 0;
    int best = 0; float bd = 1e18f;
    for (int c = 1; c <= g_spn_n; c++) {
        if (exp_district(g_spn[c]) != g_ex.hot) continue;
        float dmin = 1e18f;
        for (int j = 0; j < np; j++) { float d = exp_d2(g_spn[c], pp[j]); if (d < dmin) dmin = d; }
        if (dmin < INF_MIN_SPAWN_M * INF_MIN_SPAWN_M) continue;
        float score = dmin + (float)((c * 2654435761u + (unsigned)g_frame) % 97u);     // the nearest fit to the players, a little varied
        if (score < bd) { bd = score; best = c; }
    }
    if (!best) return inf_pick(pos, yaw, target);
    memcpy(pos, g_spn[best], 12);
    int tj = 0; float td = 1e18f;
    for (int j = 0; j < np; j++) { float d = exp_d2(pos, pp[j]); if (d < td) { td = d; tj = j; } }
    *target = ps[tj];
    *yaw = atan2f(pp[tj][0] - pos[0], pp[tj][2] - pos[2]);
    return 1;
}

// ---------------------------------------------------------------- pickups (caches and dropped packs)
static int xp_find(uint16_t id) { for (int i = 0; i < EXP_MAX_PICK; i++) if (g_xp[i].st != XP_FREE && g_xp[i].id == id) return i; return -1; }
static int xp_add(uint16_t id, const float *pos, int amt) {
    int i = xp_find(id);
    if (i < 0) for (i = 0; i < EXP_MAX_PICK && g_xp[i].st != XP_FREE; i++) {}
    if (i >= EXP_MAX_PICK) return -1;
    if (g_xp[i].st == XP_FREE) { memset(&g_xp[i], 0, sizeof g_xp[i]); g_xp[i].id = id; memcpy(g_xp[i].pos, pos, 12); g_xp[i].st = XP_WANT; }
    g_xp[i].amt = amt;
    return i;
}
static void xp_unspawn(int i) {
    if (g_xp[i].h && drops_alive(g_xp[i].h)) dc_call(fnv64("kill-entity"), 1, &g_xp[i].h);
    if (g_xp[i].bag) dc_call(fnv64("kill-entity"), 1, &g_xp[i].bag);
    g_xp[i].h = g_xp[i].bag = 0;
}
static void xp_spawn(int i) {
    float pos[3] = {g_xp[i].pos[0], g_xp[i].pos[1] + 0.06f, g_xp[i].pos[2]};
    uint64_t ret[4] = {0};
    box_spawn_like(ret, fnv64("parts"), pos, (uint64_t)(g_xp[i].amt > 0 ? g_xp[i].amt : 1));   // the pickup shows the supplies it holds
    if (!ret[0] || ret[0] == ~0ULL) { static int nf; if (LOGCAP(nf, 8)) xlog("expedition: pickup %u did not spawn", g_xp[i].id); return; }
    g_xp[i].h = ret[0]; g_xp[i].st = XP_UP; g_xp[i].up_ms = GetTickCount64();
    uint64_t a[9] = {fnv64(ISP_SAT_ACTOR), fnv64("SimpleAttachable"), 0, 0, 1, 0, 0, 0, 0};
    uint64_t o = dc_call(fnv64("spawn-object"), 9, a);
    if (o && o != ~0ULL) {
        g_xp[i].p4[0] = pos[0]; g_xp[i].p4[1] = pos[1]; g_xp[i].p4[2] = pos[2]; g_xp[i].p4[3] = (float)(g_xp[i].id * 2654435761u % 628u) / 100.0f;
        isp_bag_place(o, g_xp[i].p4);
        g_xp[i].bag = o;
    }
}
static void xp_tick(const float *me) {
    uint64_t now = GetTickCount64();
    if (g_ex_data == 1)                                               // the caches the server says still hold something
        for (int c = 0; c < g_ex.ncache && c < EXP_MAX_CACHE; c++) {
            if (!g_ex_cache[c].on) continue;
            int i = xp_find((uint16_t)c);
            if (g_ex.cache[c] > 0 && i < 0) xp_add((uint16_t)c, g_ex_cache[c].p, g_ex.cache[c]);
            else if (i >= 0 && g_ex.cache[c] <= 0 && g_xp[i].st != XP_TAKEN) { xp_unspawn(i); g_xp[i].st = XP_FREE; }   // somebody else got it
            else if (i >= 0 && g_xp[i].st == XP_TAKEN && now - g_xp[i].taken_ms > 2500) {
                if (g_ex.cache[c] > 0) { g_xp[i].amt = g_ex.cache[c]; g_xp[i].st = XP_WANT; }      // the pack was full: the rest stays
                else g_xp[i].st = XP_FREE;
            }
        }
    for (int i = 0; i < EXP_MAX_PICK; i++) {
        if (g_xp[i].st == XP_FREE) continue;
        float d2 = me ? exp_d2(me, g_xp[i].pos) : 1e18f;
        if (g_xp[i].st == XP_WANT && d2 < EXP_SPAWN_M * EXP_SPAWN_M && g_ex.me == 0) xp_spawn(i);
        else if (g_xp[i].st == XP_UP && d2 > EXP_DESPAWN_M * EXP_DESPAWN_M) { xp_unspawn(i); g_xp[i].st = XP_WANT; }
        else if (g_xp[i].st == XP_UP && now - g_xp[i].up_ms > 800 && !drops_alive(g_xp[i].h)) {      // picked up here
            g_xp[i].h = 0; xp_unspawn(i);
            g_xp[i].st = XP_TAKEN; g_xp[i].taken_ms = now;
            ex_event(2, 2, (uint8_t)g_xp[i].id, (uint8_t)(g_xp[i].id >> 8), 0);
            xlog("expedition: picked up %s %u (%d supplies) - reported", g_xp[i].id >= EXP_DROP_BASE ? "pack" : "cache", g_xp[i].id, g_xp[i].amt);
            if (g_xp[i].id >= EXP_DROP_BASE) g_xp[i].st = XP_FREE;                                 // a pack is never respawned here
        } else if (g_xp[i].st == XP_UP && g_xp[i].bag && g_xp[i].h) { uint64_t ha[2] = {g_xp[i].h, 0}; dc_call(fnv64("hide-object-for-one-frame"), 1, ha); }
    }
}
static void exp_recv(uint8_t type, uint32_t from, const uint8_t *buf, uint64_t len) {
    (void)from;
    if (type != MSG_EXP_DROP || !buf || len < 15 || !exp_live()) return;
    uint16_t id = (uint16_t)(buf[0] | buf[1] << 8);
    float p[3]; memcpy(p, buf + 3, 12);
    if (id < EXP_DROP_BASE || !__builtin_isfinite(p[0] + p[1] + p[2]) || !kill_pos_ok(p)) return;
    if (xp_add(id, p, buf[2]) >= 0) xlog("expedition: slot %u's pack (%u supplies) fell at %.1f %.1f %.1f", from, buf[2], (double)p[0], (double)p[1], (double)p[2]);
}

// ---------------------------------------------------------------- per frame
static void feature_expedition(void) {
    static uint64_t next_poll, last_ask, filter_until, spore_tick, noise_ms;
    static int me_dead, last_light = -1, last_exits[EXP_NEXIT], last_horde, drop_sent, prev_clip = -1, shots, noise_lvl;
    static float death_pos[3];
    if (g_ex_have) {
        LONG h = g_ex_have;
        if (h == 1) {
            exp_t m;
            ex_parse(g_ex_rep, &m);
            if (g_ex_req[64] && g_ex_qn) memmove(&g_ex_q[0], &g_ex_q[1], sizeof g_ex_q[0] * (size_t)--g_ex_qn);
            if (!g_ex.ok || m.on != g_ex.on) xlog("expedition: server says %.200s", g_ex_rep);
            if (g_ex.ok && g_ex.on && !m.on) xlog("expedition: ignored on=0 (the match is an expedition)");
            else g_ex = m;
            g_ex_tries = 0; g_ex_fail = 0;
        } else {
            g_ex_fail++;
            if (++g_ex_tries >= 3 && !g_ex.ok && srv_alive_within(60000)) { g_ex.ok = 1; g_ex.on = 0; xlog("expedition: no reply from the server - off this match"); }
        }
        InterlockedExchange(&g_ex_have, 0);
    }
    if (match_substate() != 6) {
        if (g_ex_live_frame) {
            g_ex_live_frame = 0; memset(&g_ex, 0, sizeof g_ex); g_ex_qn = 0; g_ex_tries = 0; g_ex_end_sent = 0;
            memset(g_xp, 0, sizeof g_xp); me_dead = 0; last_light = -1; memset(last_exits, 0, sizeof last_exits); last_horde = 0; drop_sent = 0;
            filter_until = 0; prev_clip = -1; shots = 0; noise_lvl = 0;
        }
        return;
    }
    if (g_no_exp < 0) exp_live();
    if (g_no_exp) return;
    if (!g_ex_live_frame) { g_ex_live_frame = g_t60; next_poll = g_frame; }
    if (g_ex.ok && !g_ex.on) {
        if (g_frame >= next_poll && ex_ask(0, 0, NULL, 0)) next_poll = g_frame + 300;
        return;
    }
    if (g_frame >= next_poll || (g_ex_qn && g_ex.ok && g_frame - last_ask >= 15 + 30u * (g_ex_fail > 4 ? 4 : g_ex_fail))) {
        int started = g_ex_qn ? ex_ask(g_ex_q[0].sub, g_ex_q[0].seq, g_ex_q[0].a, g_ex_q[0].n) : ex_ask(0, 0, NULL, 0);
        if (started) { next_poll = g_frame + 60 + 60 * (g_ex_fail > 5 ? 5 : g_ex_fail); last_ask = g_frame; }
    }
    if (!g_ex.ok || !g_ex.on) return;
    exp_data_load();

    // the infected: infected.c runs them from our numbers (Infested Raid rules: no co-op, no respawn hold of its own, no clock games)
    g_in.ok = 1; g_in.on = 1; g_in.raid = 1; g_in.phase = g_ex.phase == 1 ? 1 : 3; g_in.result = 0;
    g_in.alive = g_ex.alive; g_in.cap = g_ex.cap; g_in.nid = g_ex.nid;
    memcpy(g_in.want, g_ex.want, sizeof g_in.want);

    if (!(g_frame % 30)) ui_text("anim-group.scoreBanner.fader.teamPanel.modeLabel", "EXPEDITION");
    // banners: the light, the rides home, hordes
    if (g_ex.phase == 1 && g_ex.light != last_light) {
        static const char *const B[4] = {"NOON  -  FIND WHAT THE CAMP NEEDS", "THE LIGHT IS TURNING", "DUSK  -  THEY ARE GETTING BOLDER", "DARK  -  GET OUT"};
        ntf_banner(B[g_ex.light & 3], 4.0f);
        last_light = g_ex.light;
    }
    for (int e = 0; e < EXP_NEXIT; e++) {
        if (g_ex.exits[e] == 1 && last_exits[e] != 1) { char b[96]; snprintf(b, sizeof b, "RADIO: %s IS WAITING", EXP_EXIT_NAME[e]); ntf_banner(b, 5.0f); }
        if (g_ex.exits[e] == 2 && last_exits[e] == 1) { char b[96]; snprintf(b, sizeof b, "RADIO: %s HAS GONE", EXP_EXIT_NAME[e]); ntf_banner(b, 4.0f); }
        last_exits[e] = g_ex.exits[e];
    }
    if (g_ex.horde && !last_horde) ntf_banner("THEY HEARD THAT", 3.0f);
    last_horde = g_ex.horde;

    // the end: the server says the run is over -> winmm's match end (the host); the result banner (everybody)
    if (g_ex.result && !g_ex_end_sent) {
        g_ex_end_sent = 1;
        char b[96];
        if (g_ex.me == 2) snprintf(b, sizeof b, "HOME WITH %d SUPPLIES  -  CREW %d%s", g_ex.banked, g_ex.rank, g_ex.rank == 1 ? "ST" : g_ex.rank == 2 ? "ND" : g_ex.rank == 3 ? "RD" : "TH");
        else snprintf(b, sizeof b, g_ex.me == 3 ? "LOST TO THE CITY" : "YOU DID NOT COME HOME");
        ntf_banner(b, 6.0f);
        xlog("expedition: over - me %d banked %d crew rank %d", g_ex.me, g_ex.banked, g_ex.rank);
        if (inf_is_host()) ((void (*)(int))VMA(0x180062B00))(2);       // no winmm team won: the board is the crews' supplies
        return;
    }
    if (g_ex_end_sent || g_ex.ended) return;
    if (inf_is_host()) {                                               // winmm must never end the run itself (pools, clock)
        uint8_t *lo = lobby_obj();
        if (lo && !(g_frame % 30) && !IsBadWritePtr(lo + 0x2b84, 0x14)) {
            int32_t *lv = (int32_t *)(lo + 0x2b84);
            if (lv[0] < 5 || lv[1] < 5) { lv[0] = 20; lv[1] = 20; }
            float *tm = (float *)(lo + 0x2b8c);
            if (lo[0x2b94] && !lo[0x2ca4] && tm[0] > 0.0f && tm[1] < 90.0f) { tm[1] += 120.0f; tm[0] += 120.0f; }
        }
    }

    float pb[16];
    const float *pl = player_locator(pb);
    xp_tick(pl);
    if (g_ex.phase != 1 || g_ex.me != 0) {
        if (g_ex.me == 1 && g_ex.mydrop_id >= EXP_DROP_BASE && !drop_sent) {      // our pack fell where we died: everybody spawns it
            drop_sent = 1;
            uint8_t m[15]; m[0] = (uint8_t)g_ex.mydrop_id; m[1] = (uint8_t)(g_ex.mydrop_id >> 8); m[2] = (uint8_t)g_ex.mydrop_amt; memcpy(m + 3, death_pos, 12);
            if (g_send_tramp) g_send_tramp(MSG_EXP_DROP, m, sizeof m, 0xff);
            xp_add((uint16_t)g_ex.mydrop_id, death_pos, g_ex.mydrop_amt);
            xlog("expedition: our pack (%d supplies) fell at %.1f %.1f %.1f", g_ex.mydrop_amt, (double)death_pos[0], (double)death_pos[1], (double)death_pos[2]);
        }
        return;
    }
    if (!pl) return;
    uint64_t now = GetTickCount64();

    if (!(g_frame % 10)) {                                             // death (killed, not downed)
        uint64_t ps = SID_PLAYER;
        uint64_t d = dc_call(0xe93f704f02a9ecd5ULL /* character-is-dead? */, 1, &ps);
        int dead = d != ~0ULL && (d & 0xff);
        if (dead && !me_dead) { memcpy(death_pos, pl, 12); ex_event(1, 0, 0, 0, 0); xlog("expedition: we were killed - reported"); }
        me_dead = dead;
        if (dead) return;
    }
    if (!(g_frame % 60) && g_ex_data == 1)                             // standing in an open exit: report the hold every second
        for (int e = 0; e < EXP_NEXIT; e++)
            if (g_ex.exits[e] == 1 && g_ex_exit[e].on && exp_d2(pl, g_ex_exit[e].p) < g_ex_exit[e].r * g_ex_exit[e].r && __builtin_fabsf(pl[1] - g_ex_exit[e].p[1]) < 4.0f)
                { ex_event(3, 1, (uint8_t)e, 0, 0); next_poll = g_frame; break; }
    {   // noise: our shots (the clip going down) and our throws; one report per 1.5 s with the loudest level of the window
        static uint64_t last_throw;
        uint64_t w = current_weapon();
        int clip = w && w != ~0ULL && base_weapon_is_gun(base_weapon(w)) ? held_clip_rounds() : -1;
        if (prev_clip >= 0 && clip >= 0 && clip < prev_clip) { shots++; if (noise_lvl < 1) noise_lvl = 1; if (shots >= 3 && noise_lvl < 2) noise_lvl = 2; }
        prev_clip = clip;
        if (g_own_throw_ms && g_own_throw_ms != last_throw) { last_throw = g_own_throw_ms; noise_lvl = 3; }
        if (noise_lvl && now - noise_ms > 1500) {
            int d = exp_district(pl);
            if (d >= 0) ex_event(4, 2, (uint8_t)d, (uint8_t)noise_lvl, 0);
            noise_ms = now; noise_lvl = 0; shots = 0;
        }
    }
    {   // spores: a filter's air, else the spores
        int in = 0;
        for (int i = 0; i < g_ex_nspore && !in; i++) {
            float dx = pl[0] - g_ex_spore[i].p[0], dy = pl[1] - g_ex_spore[i].p[1], dz = pl[2] - g_ex_spore[i].p[2];
            in = dx * dx + dy * dy + dz * dz < g_ex_spore[i].r * g_ex_spore[i].r;
        }
        if (in && now >= filter_until && g_ex.filters > 0) {
            filter_until = now + (uint64_t)(g_ex.fsecs > 0 ? g_ex.fsecs : 60) * 1000;
            g_ex.filters--;                                            // optimistic until the next reply
            ex_event(7, 0, 0, 0, 0);
            ntf_banner("NEW FILTER", 2.0f);
        }
        if (in && now >= filter_until && now - spore_tick >= 1000) {
            spore_tick = now;
            float hp = local_hp();
            if (hp > 0.0f) {
                float nh = hp - EXP_SPORE_HP;
                uint64_t z0 = 0;
                if (nh <= 0.0f) { uint64_t zero = 0; dc_call(fnv64("set-player-health"), 1, &zero); dc_call(fnv64("kill-player"), 0, &z0); }
                else { uint64_t v = (uint64_t)(uint32_t)(int)nh; dc_call(fnv64("set-player-health"), 1, &v); }
            }
        }
        g_ex_in_spores = in;
        g_ex_filter_left = filter_until > now ? (int)((filter_until - now) / 1000) : 0;
    }
}
static void feature_expedition_draw(void) {
    if (!exp_live() || hud_hidden()) return;
    char b[128];
    if (g_ex.phase == 0) {
        snprintf(b, sizeof b, "EXPEDITION  -  SEATTLE  -  IN %d s  -  YOUR CREW: %d", g_ex.drop_in, g_ex.mysq + 1);
        int_plain(640.0f, 92.0f, 18.0f, 0xffe8e2d0U, b, 1);
        int_plain(640.0f, 116.0f, 15.0f, 0xffb8b2a0U, "BRING HOME WHAT THE CAMP NEEDS. BE OUT BEFORE DARK.", 1);
        return;
    }
    if (g_ex.result || g_ex_end_sent) return;
    snprintf(b, sizeof b, "%s  %s   PACK %d / %d   FILTERS %d", g_ex.time, EXP_LIGHT[g_ex.light & 3], g_ex.pack, g_ex.packmax, g_ex.filters);
    int_plain(640.0f, 92.0f, 18.0f, g_ex.light >= 3 ? 0xffd9a07aU : 0xffe8e2d0U, b, 1);
    int open = -1;
    for (int e = 0; e < EXP_NEXIT; e++) if (g_ex.exits[e] == 1) open = e;
    if (g_ex.me == 2) snprintf(b, sizeof b, "YOU GOT OUT  -  %d SUPPLIES HOME", g_ex.banked);
    else if (g_ex.me == 1) snprintf(b, sizeof b, "KILLED  -  YOUR PACK IS IN THE STREET");
    else if (g_ex.me >= 3) snprintf(b, sizeof b, g_ex.me == 5 ? "WATCHING  -  THE CREWS WENT IN AT NOON" : "LOST TO THE CITY");
    else if (g_ex.hold > 0 && open >= 0) snprintf(b, sizeof b, "GETTING OUT  %d / %d", g_ex.hold, g_ex.extract);
    else if (open >= 0) snprintf(b, sizeof b, "%s  -  LEAVES IN %d:%02d", EXP_EXIT_NAME[open], g_ex.closes / 60, g_ex.closes % 60);
    else if (g_ex.nexit) snprintf(b, sizeof b, "NEXT RIDE OUT IN %d:%02d", g_ex.nexit / 60, g_ex.nexit % 60);
    else b[0] = 0;
    if (b[0]) int_plain(640.0f, 116.0f, 16.0f, g_ex.me == 0 ? 0xffe8e2d0U : 0xff9a9a9aU, b, 1);
    if (g_ex.me == 0 && g_ex_in_spores) {
        if (g_ex_filter_left > 0) snprintf(b, sizeof b, "SPORES  -  FILTER %d s", g_ex_filter_left);
        else snprintf(b, sizeof b, "SPORES  -  NO FILTER  -  GET OUT");
        int_plain(640.0f, 140.0f, 16.0f, g_ex_filter_left > 0 ? 0xffc8d08aU : 0xffe07a6aU, b, 1);
    }
}
