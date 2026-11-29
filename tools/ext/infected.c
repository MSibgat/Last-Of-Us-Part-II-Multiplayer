// infected.c - infected in matches: HOLDOUT (co-op waves) and INFESTED RAID (Supply Raid with roaming infected) for t2r-ext.
// Included from t2r-ext.c after survivors.c. Server side: tools/infected.py (op 0xC2 / 0xC3). Art: dc_data_patches INFECTED_* (build flag
// T2R_INFECTED=1 puts the runner / clicker models, animation packs, banks and voices into the MP level; without it every spawn fails and logs).
//
// Who decides what:
//  - the SERVER: which kinds and how many may be alive now (reply want=r,c,s,sh,b), wave numbers, ids (nid), kills, the result;
//  - the HOST: spawns what the server wants with the engine's own AI (c-spawn-npc-debug, class "Infected", archetype infected-runner /
//    infected-clicker), picks a spawn point away from the players and a target player, reports the spawn (sub 2) and tells every client
//    (MSG_INF_SPAWN); every 0.5 s it sends positions and targets (MSG_INF_STATE);
//  - EVERY CLIENT: spawns the same infected locally with AI on (natural animation and attacks against its own player), follows the host's
//    target, and snaps a copy that drifted more than INF_SNAP_M back onto the host's position; the client that sees a copy die reports
//    the kill (sub 3) and tells the others (MSG_INF_KILL), who kill their copy (npc-kill). Copies are never removed (process removal
//    outside the frame's quiet point crashed the customize stage, see customize_stage.c): killed copies stay as corpses; the level unload
//    clears them.
//  - HOLDOUT: every player is everyone's teammate (is_teammate: no friendly damage, allies on the radar / name tags); the host holds
//    respawns during a wave and grants them at the break (as Survivors); both team pools are kept topped up and winmm's clock running
//    (the waves end the match); won / lost -> winmm's match end.
// The engine natives' argument layouts were not available when this was written (dcnames.h is private): every call logs its return value
// once ('infected: native ... -> ...') so the first test session shows which need fixing. Switch: t2r-no-infected.txt = off.

#define MSG_INF_SPAWN 0xB0            // peer msg (ours, from the host): [u16 id][u8 kind][u8 look][f32 x y z][f32 yaw][u8 target slot]
#define MSG_INF_STATE 0xB1            // peer msg (ours, from the host): [u8 n] n x [u16 id][f32 x y z][u8 target slot]
#define MSG_INF_KILL  0xB2            // peer msg (ours, any client): [u16 id]
#define INF_MAX 32
#define INF_SNAP_M 3.0f
#define INF_MIN_SPAWN_M 22.0f         // a spawn point at least this far from every living player when one exists

static const char *const INF_ARCH[5] = {"infected-runner", "infected-clicker", "infected-stalker", "infected-clicker", "infected-clicker"};
static const char *const INF_LOOK[5][2] = {           // = dc_data_patches INFECTED_LOOKS (stalker / shambler / bloater: not in the first roster)
    {"runnermilitia-male-01", "runnermilitia-male-01"}, {"clickerfall-male-02", "clickerfall-female-02"},
    {"stalker-male-02", "stalker-female-01"}, {"shambler-01", "shambler-01"}, {"bloater-01", "bloater-01"}};

static int exp_owns(void);                         // expedition.c: 1 = an Expedition match (its server ledger owns the infected)
static void exp_inf_event(uint8_t sub, uint8_t a0, uint8_t a1, uint8_t a2);   // expedition.c: our spawn / kill reports, to op 0xA4
static int exp_pick(float pos[3], float *yaw, uint8_t *target);              // expedition.c: spawn near the hottest district
static int exp_spawner(void);                                                 // expedition.c: we run our district's infected (server's ihost=)

typedef struct {
    int ok, on, raid, phase, wave, waves, alive, cap, want[5], nid, left, kills, wkills, wtotal, up, here, out, result, ended;
} inf_t;                                           // phase 0 pre, 1 wave / live, 2 break, 3 over; result 0 none, 1 won, 2 lost
static inf_t g_in;
static int g_no_inf = -1;
static volatile LONG g_in_busy, g_in_have;
static uint8_t g_in_req[64 + 1 + 2 + 3];
static int g_in_req_len;
static char g_in_rep[512];
static struct { uint8_t sub, a0, a1, a2; uint16_t seq; } g_in_q[24];
static int g_in_qn, g_in_tries, g_in_fail, g_in_ended_sent;
static uint16_t g_in_seq;
static uint64_t g_in_live_frame;
static struct { uint16_t id; uint8_t kind, target, dead, mine; uint64_t proc, uid; float host[3]; uint64_t host_at; } g_inf[INF_MAX];

static DWORD WINAPI in_worker(LPVOID arg) {
    (void)arg;
    HMODULE ws = LoadLibraryA("ws2_32.dll");
    t2r_sin a;
    t2r_net net;
    LONG res = 2;
    if (ws && hm_server(&a) && t2r_net_load(&net, ws)) {
        uint8_t frame[3 + sizeof g_in_req];
        int n = g_in_req_len + 1;
        frame[0] = (uint8_t)n; frame[1] = 0; frame[2] = 0xC2;
        memcpy(frame + 3, g_in_req, g_in_req_len);
        char rep[sizeof g_in_rep];
        int got = t2r_rpc(&net, &a, frame, n + 2, rep, (int)sizeof rep - 1, 2000, 2000, 2000, NULL);
        int ln = got >= 3 ? (rep[0] & 0xff) + ((rep[1] & 0xff) << 8) : 0;
        if (ln >= 1 && got >= ln + 2 && (uint8_t)rep[2] == 0xC3 && ln < (int)sizeof g_in_rep) {
            memcpy(g_in_rep, rep + 3, ln - 1);
            g_in_rep[ln - 1] = 0;
            res = 1;
            srv_mark_alive();
        }
    }
    InterlockedExchange(&g_in_have, res);
    InterlockedExchange(&g_in_busy, 0);
    return 0;
}
static int in_ask(uint8_t sub, uint16_t seq, uint8_t a0, uint8_t a1, uint8_t a2, int nargs) {
    static char tok[65];
    if (!tok[0] && !clan_token(tok)) { tok[0] = 0; return 0; }
    if (g_in_have || InterlockedCompareExchange(&g_in_busy, 1, 0)) return 0;
    memcpy(g_in_req, tok, 64);
    g_in_req[64] = sub;
    g_in_req[65] = (uint8_t)seq; g_in_req[66] = (uint8_t)(seq >> 8);
    g_in_req[67] = a0; g_in_req[68] = a1; g_in_req[69] = a2;
    g_in_req_len = 67 + nargs;
    HANDLE h = CreateThread(NULL, 0, in_worker, NULL, 0, NULL);
    if (!h) { InterlockedExchange(&g_in_busy, 0); return 0; }
    CloseHandle(h);
    return 1;
}
static void in_parse(const char *t, inf_t *m) {
    char k[16], v[48];
    int n;
    memset(m, 0, sizeof *m);
    while (sscanf(t, " %15[^= ]=%47s%n", k, v, &n) == 2) {
        int x = atoi(v);
        if (!strcmp(k, "on")) m->on = x;
        else if (!strcmp(k, "mode")) m->raid = !strcmp(v, "infested-raid");
        else if (!strcmp(k, "phase")) m->phase = !strcmp(v, "wave") || !strcmp(v, "live") ? 1 : !strcmp(v, "break") ? 2 : !strcmp(v, "over") ? 3 : 0;
        else if (!strcmp(k, "wave")) m->wave = x;
        else if (!strcmp(k, "waves")) m->waves = x;
        else if (!strcmp(k, "alive")) m->alive = x;
        else if (!strcmp(k, "cap")) m->cap = x;
        else if (!strcmp(k, "want")) sscanf(v, "%d,%d,%d,%d,%d", &m->want[0], &m->want[1], &m->want[2], &m->want[3], &m->want[4]);
        else if (!strcmp(k, "nid")) m->nid = x;
        else if (!strcmp(k, "left")) m->left = x;
        else if (!strcmp(k, "kills")) m->kills = x;
        else if (!strcmp(k, "wkills")) m->wkills = x;
        else if (!strcmp(k, "wtotal")) m->wtotal = x;
        else if (!strcmp(k, "up")) m->up = x;
        else if (!strcmp(k, "here")) m->here = x;
        else if (!strcmp(k, "out")) m->out = x;
        else if (!strcmp(k, "result")) m->result = !strcmp(v, "won") ? 1 : !strcmp(v, "lost") ? 2 : 0;
        else if (!strcmp(k, "ended")) m->ended = x;
        t += n;
    }
    m->ok = 1;
}
static void in_event(uint8_t sub, uint8_t a0, uint8_t a1, uint8_t a2) {
    if (exp_owns()) { exp_inf_event(sub, a0, a1, a2); return; }
    if (g_in_qn >= (int)(sizeof g_in_q / sizeof g_in_q[0])) return;
    if (!++g_in_seq) g_in_seq = 1;
    g_in_q[g_in_qn].sub = sub; g_in_q[g_in_qn].a0 = a0; g_in_q[g_in_qn].a1 = a1; g_in_q[g_in_qn].a2 = a2; g_in_q[g_in_qn].seq = g_in_seq;
    g_in_qn++;
}
static int inf_live(void) {
    if (g_no_inf < 0) { FILE *f = exe_side_open("t2r-no-infected.txt", "r"); g_no_inf = f != NULL; if (f) fclose(f); }
    return !g_no_inf && g_in.ok && g_in.on && match_substate() == 6;
}
static int inf_coop(void) { return inf_live() && !g_in.raid; }                   // is_teammate: Holdout = every player is an ally
static int inf_hold_respawn(void) { return inf_coop() && !g_in_ended_sent && !g_in.result && (g_in.phase == 0 || g_in.phase == 1); }
static int inf_is_host(void) { return exp_owns() ? exp_spawner() : *(volatile uint8_t *)VMA(HM_ROLE) == 1; }   // Expedition: the district spawner

static void inf_log_native(const char *what, uint64_t r) {
    static uint64_t seen[16]; static int ns;
    uint64_t k = fnv64(what);
    for (int i = 0; i < ns; i++) if (seen[i] == k) return;
    if (ns < 16) seen[ns++] = k;
    xlog("infected: native %s -> %llx%s", what, (unsigned long long)r, r == ~0ULL ? " (no such native / refused)" : "");
}
static uint64_t inf_bf(const float *pos, float yaw) {
    static __attribute__((aligned(16))) float tp[4], tr[4];
    tp[0] = pos[0]; tp[1] = pos[1]; tp[2] = pos[2]; tp[3] = 1.0f;
    tr[0] = 0; tr[1] = sinf(yaw * 0.5f); tr[2] = 0; tr[3] = cosf(yaw * 0.5f);
    uint64_t a[5] = {(uint64_t)tp, (uint64_t)tr, 0, 0, 0};
    uint64_t bf = dc_call(0x871ec52cc86b7427ULL /* alloc-bound-frame */, 5, a);
    return bf == ~0ULL ? 0 : bf;
}
// the object id natives take for a player slot: our own body = SID_PLAYER, a puppet = its handle (peer +0x60)
static uint64_t inf_target_obj(uint32_t slot) {
    uint32_t me = *(uint32_t *)VMA(0x180138090);
    if (slot == me) return SID_PLAYER;
    if (slot >= T2R_MAX_PEERS) return 0;
    uint8_t *peer = t2r_peer(slot);
    return peer && peer[4] ? *(uint64_t *)(peer + 0x60) : 0;
}
static int inf_find(uint16_t id) { for (int i = 0; i < INF_MAX; i++) if (g_inf[i].id == id && g_inf[i].proc) return i; return -1; }
static void inf_set_target(int i, uint8_t slot) {
    uint64_t t = inf_target_obj(slot);
    if (!t || !g_inf[i].uid) return;
    uint64_t a[2] = {g_inf[i].uid, t};
    inf_log_native("npc-force-target", dc_call(fnv64("npc-force-target"), 2, a));
    uint64_t b[2] = {g_inf[i].uid, t};
    inf_log_native("npc-make-aware-of", dc_call(fnv64("npc-make-aware-of"), 2, b));
    g_inf[i].target = slot;
}
// spawn one copy (host and clients alike): its own AI, the host's target
static int inf_spawn_local(uint16_t id, uint8_t kind, uint8_t look, const float *pos, float yaw, uint8_t target) {
    if (kind > 4 || inf_find(id) >= 0) return -1;
    int i = 0;
    while (i < INF_MAX && g_inf[i].proc && !g_inf[i].dead) i++;
    if (i == INF_MAX) { i = 0; while (i < INF_MAX && g_inf[i].proc) i++; }
    if (i == INF_MAX) { static int nf; if (LOGCAP(nf, 5)) xlog("infected: copy table full - id %u not spawned here", id); return -1; }
    uint64_t bf = inf_bf(pos, yaw);
    if (!bf) return -1;
    static char name[INF_MAX][24];
    snprintf(name[i], sizeof name[i], "t2r-inf-%u", id);
    uint64_t args[8] = {bf, (uint64_t)name[i], (uint64_t)INF_LOOK[kind][look & 1], fnv64("Infected"), fnv64(INF_ARCH[kind]), 0, 0, 0};
    uint64_t proc = dc_call(fnv64("c-spawn-npc-debug"), 8, args);
    inf_log_native("c-spawn-npc-debug", proc);
    if (!proc || proc == ~0ULL || IsBadReadPtr((void *)(proc + 0x94), 4)) {
        static int nf; if (LOGCAP(nf, 10)) xlog("infected: id %u (%s %s) did not spawn - is the infected art in this build (T2R_INFECTED=1)?", id, INF_ARCH[kind], INF_LOOK[kind][look & 1]);
        return -1;
    }
    uint64_t pa = proc;
    uint64_t uid = dc_call(fnv64("get-process-user-id"), 1, &pa);
    memset(&g_inf[i], 0, sizeof g_inf[i]);
    g_inf[i].id = id; g_inf[i].kind = kind; g_inf[i].proc = proc; g_inf[i].uid = uid == ~0ULL ? 0 : uid;
    memcpy(g_inf[i].host, pos, 12); g_inf[i].host_at = GetTickCount64();
    inf_set_target(i, target);
    xlog("infected: id %u %s spawned at %.1f %.1f %.1f -> target slot %u", id, INF_ARCH[kind], (double)pos[0], (double)pos[1], (double)pos[2], target);
    return i;
}
static int inf_pos(int i, float out[3]) {
    float w[8];
    if (!g_inf[i].proc || IsBadReadPtr((void *)(g_inf[i].proc + 0x94), 4)) return 0;
    if (!proc_world((uint8_t *)g_inf[i].proc, w)) return 0;
    memcpy(out, w, 12);
    return 1;
}
static void inf_kill_local(int i, const char *why) {
    if (i < 0 || g_inf[i].dead) return;
    g_inf[i].dead = 1;
    if (g_inf[i].uid) { uint64_t a = g_inf[i].uid; inf_log_native("npc-kill", dc_call(fnv64("npc-kill"), 1, &a)); }
    xlog("infected: id %u killed here (%s)", g_inf[i].id, why);
}
static void inf_recv(uint8_t type, uint32_t from, const uint8_t *buf, uint64_t len) {
    if (!buf || !inf_live()) return;
    if (type == MSG_INF_KILL && len >= 2) {
        uint16_t id = (uint16_t)(buf[0] | buf[1] << 8);
        inf_kill_local(inf_find(id), "a peer saw it die");
        return;
    }
    if (inf_is_host() || (!exp_owns() && !pt_host_slot_ok(from))) return;   // spawns and positions come from the host only (Expedition: a district spawner)
    if (type == MSG_INF_SPAWN && len >= 21) {
        float p[3], yaw; memcpy(p, buf + 4, 12); memcpy(&yaw, buf + 16, 4);
        if (!__builtin_isfinite(p[0] + p[1] + p[2] + yaw)) return;
        inf_spawn_local((uint16_t)(buf[0] | buf[1] << 8), buf[2], buf[3], p, yaw, buf[20]);
    } else if (type == MSG_INF_STATE && len >= 1) {
        int n = buf[0];
        if (len < 1 + (uint64_t)n * 15) return;
        for (int k = 0; k < n; k++) {
            const uint8_t *e = buf + 1 + k * 15;
            int i = inf_find((uint16_t)(e[0] | e[1] << 8));
            if (i < 0 || g_inf[i].dead) continue;
            float p[3]; memcpy(p, e + 2, 12);
            if (!__builtin_isfinite(p[0] + p[1] + p[2])) continue;
            memcpy(g_inf[i].host, p, 12); g_inf[i].host_at = GetTickCount64();
            if (e[14] != g_inf[i].target) inf_set_target(i, e[14]);
        }
    }
}
// HOST: the spawn point farthest from every living player (at least INF_MIN_SPAWN_M when one is), and the nearest living player as target
static int inf_pick(float pos[3], float *yaw, uint8_t *target) {
    spawners_refresh();
    if (g_spn_n < 1) return 0;
    float pp[T2R_MAX_PEERS][3]; uint8_t ps[T2R_MAX_PEERS]; int np = 0;
    for (uint32_t s = 0; s < T2R_MAX_PEERS; s++) { float w[8]; if (spn_slot(s, w) == 1) { memcpy(pp[np], w, 12); ps[np++] = (uint8_t)s; } }
    if (!np) return 0;
    int best = 0; float bd = -1.0f;
    for (int c = 1; c <= g_spn_n; c++) {
        float dmin = 1e9f;
        for (int j = 0; j < np; j++) { float dx = g_spn[c][0] - pp[j][0], dz = g_spn[c][2] - pp[j][2], d = __builtin_sqrtf(dx * dx + dz * dz); if (d < dmin) dmin = d; }
        float score = dmin >= INF_MIN_SPAWN_M ? 1000.0f - dmin + (float)((c * 2654435761u + (unsigned)g_frame) % 97u) : dmin;   // far enough: varied; else as far as possible
        if (score > bd) { bd = score; best = c; }
    }
    memcpy(pos, g_spn[best], 12);
    int tj = 0; float td = 1e9f;
    for (int j = 0; j < np; j++) { float dx = pos[0] - pp[j][0], dz = pos[2] - pp[j][2], d = dx * dx + dz * dz; if (d < td) { td = d; tj = j; } }
    *target = ps[tj];
    *yaw = atan2f(pp[tj][0] - pos[0], pp[tj][2] - pos[2]);
    return 1;
}
static void inf_host_tick(void) {
    static uint64_t next_state, next_spawn;
    uint64_t now = GetTickCount64();
    if (now >= next_spawn && g_in.phase == 1 && !g_in.result) {
        next_spawn = now + 700;                                       // at most one spawn per 0.7 s (no burst of processes in one frame)
        for (int k = 0; k < 5; k++) {
            if (g_in.want[k] <= 0) continue;
            float pos[3], yaw; uint8_t tg;
            if (!(exp_owns() ? exp_pick(pos, &yaw, &tg) : inf_pick(pos, &yaw, &tg))) break;
            uint16_t id = (uint16_t)(g_in.nid ? g_in.nid : 1);
            uint8_t look = (uint8_t)(id & 1);
            if (inf_spawn_local(id, (uint8_t)k, look, pos, yaw, tg) < 0) { next_spawn = now + 5000; break; }
            uint8_t m[21]; m[0] = (uint8_t)id; m[1] = (uint8_t)(id >> 8); m[2] = (uint8_t)k; m[3] = look;
            memcpy(m + 4, pos, 12); memcpy(m + 16, &yaw, 4); m[20] = tg;
            if (g_send_tramp) g_send_tramp(MSG_INF_SPAWN, m, sizeof m, 0xff);
            in_event(2, (uint8_t)k, (uint8_t)id, (uint8_t)(id >> 8));
            g_in.want[k]--; g_in.nid = (int)id + 1;                   // optimistic until the next reply
            break;
        }
    }
    if (now >= next_state) {                                          // positions + targets, 2 per second
        next_state = now + 500;
        uint8_t m[1 + 16 * 15]; int n = 0;
        for (int i = 0; i < INF_MAX && n < 16; i++) {
            float p[3];
            if (!g_inf[i].proc || g_inf[i].dead || !inf_pos(i, p)) continue;
            uint8_t *e = m + 1 + n * 15;
            e[0] = (uint8_t)g_inf[i].id; e[1] = (uint8_t)(g_inf[i].id >> 8); memcpy(e + 2, p, 12);
            {   // the nearest living player is its target (a dead / left target is replaced at once)
                int best = -1; float bd = 1e18f;
                for (uint32_t sl = 0; sl < T2R_MAX_PEERS; sl++) {
                    float w[8];
                    if (spn_slot(sl, w) != 1) continue;
                    float dx = w[0] - p[0], dz = w[2] - p[2], d = dx * dx + dz * dz;
                    if (d < bd) { bd = d; best = (int)sl; }
                }
                if (best >= 0 && (uint8_t)best != g_inf[i].target) inf_set_target(i, (uint8_t)best);
            }
            e[14] = g_inf[i].target;
            n++;
        }
        m[0] = (uint8_t)n;
        if (n && g_send_tramp) g_send_tramp(MSG_INF_STATE, m, 1 + (uint64_t)n * 15, 0xff);
    }
}
static void inf_client_tick(void) {
    uint64_t now = GetTickCount64();
    for (int i = 0; i < INF_MAX; i++) {                               // drift: back onto the host's position
        if (!g_inf[i].proc || g_inf[i].dead || now - g_inf[i].host_at > 2000) continue;
        float p[3];
        if (!inf_pos(i, p)) continue;
        float dx = p[0] - g_inf[i].host[0], dz = p[2] - g_inf[i].host[2];
        if (dx * dx + dz * dz > INF_SNAP_M * INF_SNAP_M && g_inf[i].uid) {
            float yaw = 0.0f;
            uint64_t bf = inf_bf(g_inf[i].host, yaw);
            uint64_t a[2] = {g_inf[i].uid, bf};
            if (bf) inf_log_native("set-object-locator", dc_call(fnv64("set-object-locator"), 2, a));
        }
    }
}

static void feature_infected(void) {
    static uint64_t next_poll, last_ask;
    static int me_dead, dead_wave, last_phase = -1;
    if (g_in_have) {
        LONG h = g_in_have;
        if (h == 1) {
            inf_t m;
            in_parse(g_in_rep, &m);
            if (g_in_req[64] && g_in_qn) memmove(&g_in_q[0], &g_in_q[1], sizeof g_in_q[0] * (size_t)--g_in_qn);
            if (!g_in.ok || m.on != g_in.on) xlog("infected: server says %s", g_in_rep);
            if (g_in.ok && g_in.on && !m.on) xlog("infected: ignored on=0 (the match is an infected mode)");
            else g_in = m;
            g_in_tries = 0; g_in_fail = 0;
        } else {
            g_in_fail++;
            if (++g_in_tries >= 3 && !g_in.ok && srv_alive_within(60000)) { g_in.ok = 1; g_in.on = 0; xlog("infected: no reply from the server - off this match"); }
        }
        InterlockedExchange(&g_in_have, 0);
    }
    if (match_substate() != 6) {
        if (g_in_live_frame) {
            g_in_live_frame = 0; memset(&g_in, 0, sizeof g_in); g_in_qn = 0; g_in_tries = 0; g_in_ended_sent = 0;
            memset(g_inf, 0, sizeof g_inf); me_dead = 0; dead_wave = 0; last_phase = -1;
        }
        return;
    }
    if (g_no_inf < 0) inf_live();
    if (g_no_inf) return;
    if (!g_in_live_frame) { g_in_live_frame = g_t60; next_poll = g_frame; }
    if (exp_owns()) goto run;                                         // Expedition: expedition.c fills g_in from its own server and owns banners / the end
    if (g_in.ok && !g_in.on) {
        if (g_frame >= next_poll && in_ask(0, 0, 0, 0, 0, 0)) next_poll = g_frame + 300;
        return;
    }
    if (g_frame >= next_poll || (g_in_qn && g_in.ok && g_frame - last_ask >= 15 + 30u * (g_in_fail > 4 ? 4 : g_in_fail))) {
        int started = g_in_qn ? in_ask(g_in_q[0].sub, g_in_q[0].seq, g_in_q[0].a0, g_in_q[0].a1, g_in_q[0].a2, g_in_q[0].sub == 1 ? 1 : g_in_q[0].sub == 2 ? 3 : 2)
                              : in_ask(0, 0, 0, 0, 0, 0);
        if (started) { next_poll = g_frame + 60 + 60 * (g_in_fail > 5 ? 5 : g_in_fail); last_ask = g_frame; }
    }
    if (!g_in.ok || !g_in.on) return;
    if (!(g_frame % 30)) ui_text("anim-group.scoreBanner.fader.teamPanel.modeLabel", g_in.raid ? "INFESTED RAID" : "HOLDOUT");
    if (g_in.phase != last_phase) {                                     // banners + the break's respawns
        char b[64];
        if (!g_in.raid && g_in.phase == 1) { snprintf(b, sizeof b, "WAVE %d", g_in.wave); ntf_banner(b, 3.0f); }
        if (!g_in.raid && g_in.phase == 2) {
            snprintf(b, sizeof b, "WAVE %d CLEARED", g_in.wave); ntf_banner(b, 4.0f);
            if (inf_is_host())
                for (uint32_t s = 0; s < T2R_MAX_PEERS && s < 8; s++) { uint8_t *ss = ss_rec(s); if (ss && !IsBadReadPtr(ss, 12) && ss[0]) respawn_call(s); }
        }
        xlog("infected: %s phase %d wave %d", g_in.raid ? "raid" : "holdout", g_in.phase, g_in.wave);
        last_phase = g_in.phase;
    }
    if (g_in.result && !g_in_ended_sent) {
        g_in_ended_sent = 1;
        ntf_banner(g_in.result == 1 ? "HOLDOUT SURVIVED" : "OVERRUN", 5.0f);
        xlog("infected: holdout %s at wave %d (%d kills) - match end", g_in.result == 1 ? "won" : "lost", g_in.wave, g_in.kills);
        ((void (*)(int))VMA(0x180062B00))(g_in.result == 1 ? g_in.wave % 2 : 2);     // (co-op: no team to name; a loss is a draw on the card)
        return;
    }
    if (g_in_ended_sent || g_in.ended) return;
    if (!g_in.raid) {                                                   // Holdout: winmm must never end the match itself
        uint8_t *lo = lobby_obj();
        if (lo && !(g_frame % 30) && !IsBadWritePtr(lo + 0x2b84, 0x14)) {
            int32_t *lv = (int32_t *)(lo + 0x2b84);
            if (lv[0] < 5 || lv[1] < 5) { lv[0] = 20; lv[1] = 20; }
            float *tm = (float *)(lo + 0x2b8c);
            if (lo[0x2b94] && !lo[0x2ca4] && tm[0] > 0.0f && tm[1] < 90.0f) { tm[1] += 120.0f; tm[0] += 120.0f; }
        }
    }
run:
    if (inf_is_host()) inf_host_tick(); else inf_client_tick();
    if (!(g_frame % 10)) {
        for (int i = 0; i < INF_MAX; i++) {                             // a copy died here: the kill is reported once and told to the others
            if (!g_inf[i].proc || g_inf[i].dead || !g_inf[i].uid) continue;
            uint64_t a = g_inf[i].uid;
            uint64_t d = dc_call(fnv64("npc-killed?"), 1, &a);
            inf_log_native("npc-killed?", d);
            if (d != ~0ULL && (d & 0xff)) {
                g_inf[i].dead = 1;
                uint8_t m[2] = {(uint8_t)g_inf[i].id, (uint8_t)(g_inf[i].id >> 8)};
                if (g_send_tramp) g_send_tramp(MSG_INF_KILL, m, 2, 0xff);
                in_event(3, m[0], m[1], 0);
                xlog("infected: id %u died here - reported", g_inf[i].id);
            }
        }
        if (!g_in.raid) {
            uint64_t ps = SID_PLAYER;
            uint64_t d = dc_call(0xe93f704f02a9ecd5ULL /* character-is-dead? */, 1, &ps);
            int dead = d != ~0ULL && (d & 0xff);
            if (dead && !me_dead && g_in.phase == 1 && dead_wave != g_in.wave) { dead_wave = g_in.wave; in_event(1, (uint8_t)g_in.wave, 0, 0); }
            me_dead = dead;
        }
    }
}
static void feature_infected_draw(void) {
    if (!inf_live() || exp_owns() || g_in_ended_sent || hud_hidden() || g_in.raid || g_in.result) return;
    char b[96];
    if (g_in.phase == 0) snprintf(b, sizeof b, "HOLDOUT  -  WAVE 1 IN %d s  -  SURVIVE %d WAVES", g_in.left, g_in.waves);
    else if (g_in.phase == 2) snprintf(b, sizeof b, "WAVE %d CLEARED  -  NEXT WAVE IN %d s", g_in.wave, g_in.left);
    else snprintf(b, sizeof b, "WAVE %d / %d   INFECTED %d / %d   %d STANDING", g_in.wave, g_in.waves, g_in.wkills, g_in.wtotal, g_in.up);
    int_plain(640.0f, 92.0f, 18.0f, g_in.out ? 0xff9a9a9aU : 0xffe8e2d0U, b, 1);
    if (g_in.out && g_in.phase == 1) int_plain(640.0f, 116.0f, 16.0f, 0xff9a9a9aU, "DOWN - BACK AT THE BREAK", 1);
}
