// survivors.c - TLOU 2013 Factions SURVIVORS mode for t2r-ext: rounds without respawns, first team to N round wins takes the match.
// Included from t2r-ext.c after interrogation_hud.c (it uses t2r-ext's statics and the Interrogation file's helpers' patterns).
//
// The server decides whether a match is a Survivors match (the FIND MATCH pick / daemon T2R_MODE=survivors) and keeps the rounds
// (tools/survivors.py); this file only acts and reports:
//  - asks the server once a match goes live (op 0xAC sub 0, every second); reply on=0 -> nothing here runs this match;
//  - our deaths are reported once per round (sub 1 [round]); the server ends a round when a team has nobody standing, or on the round clock;
//  - HOST, while a round is live (and in the warm-up): every respawn request is held (respawn_host_hook asks surv_hold_respawn()), so a dead
//    player stays out for the rest of the round (spectating, as after a 2013 Survivors death);
//  - every client keeps both team reinforcement pools at 1: winmm never sees a team out of lives, so it never ends the match by itself
//    (the round logic is the server's), and overtime.c / the time-out tie-break never trigger;
//  - every client keeps winmm's match clock above SURV_CLOCK_FLOOR s while the server has no winner (the rounds have their own clock);
//  - INTERMISSION (phase inter): the host grants every held respawn; when the next round goes live the living are healed to full;
//  - WIN: the reply has win=<team> -> every client calls winmm's match end FUN_180062b00(team) (the host's copy sends op 0x12), as Interrogation does;
//  - HUD: a status line (round, score, players standing, round clock) from the marker draw hook, banners for round start / end.
// Not yet: putting the living back on their team's spawn points at a new round (they are healed where they stand); a daemon restart
// mid-match loses the round record (the client then ignores on=0 and plays on until the clock).
// Switch: t2r-no-survivors.txt next to the exe = off whatever the server says. Log prefix "survivors:".

#define SURV_CLOCK_FLOOR 90.0f         // s: winmm's match clock never runs below this while the rounds go on

typedef struct {
    int ok, on, team, round, phase;    // phase 0 pre (warm-up), 1 live, 2 intermission, 3 over
    int w[2], s[2], n[2], left, target, last, out, win, ended;
} surv_t;
static surv_t g_sv;                                  // last reply (game thread copy)
static int g_no_surv = -1;                           // t2r-no-survivors.txt (-1 = not read yet)
static volatile LONG g_sv_busy, g_sv_have;           // request in flight / reply waiting (1 ok, 2 failed)
static uint8_t g_sv_req[64 + 1 + 2 + 1];
static int g_sv_req_len;
static char g_sv_rep[512];
static struct { uint8_t sub, arg; uint16_t seq; } g_sv_q[8];     // events waiting for the server's ack
static int g_sv_qn, g_sv_tries, g_sv_fail, g_sv_ended_sent;
static uint16_t g_sv_seq;
static uint64_t g_sv_live_frame;
static float g_sv_maxhp;                             // the highest health seen this match = full health (no max-health native in MP)

static DWORD WINAPI sv_worker(LPVOID arg) {
    (void)arg;
    HMODULE ws = LoadLibraryA("ws2_32.dll");
    t2r_sin a;
    t2r_net net;
    LONG res = 2;
    if (ws && hm_server(&a) && t2r_net_load(&net, ws)) {
        uint8_t frame[3 + sizeof g_sv_req];
        int n = g_sv_req_len + 1;
        frame[0] = (uint8_t)n; frame[1] = 0; frame[2] = 0xAC;
        memcpy(frame + 3, g_sv_req, g_sv_req_len);
        char rep[sizeof g_sv_rep];
        int got = t2r_rpc(&net, &a, frame, n + 2, rep, (int)sizeof rep - 1, 2000, 2000, 2000, NULL);
        int ln = got >= 3 ? (rep[0] & 0xff) + ((rep[1] & 0xff) << 8) : 0;
        if (ln >= 1 && got >= ln + 2 && (uint8_t)rep[2] == 0xAD && ln < (int)sizeof g_sv_rep) {
            memcpy(g_sv_rep, rep + 3, ln - 1);
            g_sv_rep[ln - 1] = 0;
            res = 1;
            srv_mark_alive();
        }
    }
    InterlockedExchange(&g_sv_have, res);
    InterlockedExchange(&g_sv_busy, 0);
    return 0;
}
static int sv_ask(uint8_t sub, uint16_t seq, uint8_t arg) {      // 1 = request started
    static char tok[65];
    if (!tok[0] && !clan_token(tok)) { tok[0] = 0; return 0; }
    if (g_sv_have || InterlockedCompareExchange(&g_sv_busy, 1, 0)) return 0;
    memcpy(g_sv_req, tok, 64);
    g_sv_req[64] = sub;
    g_sv_req[65] = (uint8_t)seq; g_sv_req[66] = (uint8_t)(seq >> 8);
    g_sv_req[67] = arg;
    g_sv_req_len = 68;
    HANDLE h = CreateThread(NULL, 0, sv_worker, NULL, 0, NULL);
    if (!h) { InterlockedExchange(&g_sv_busy, 0); return 0; }
    CloseHandle(h);
    return 1;
}
static void sv_parse(const char *t, surv_t *m) {
    char k[16], v[32];
    int n;
    memset(m, 0, sizeof *m);
    m->win = -1; m->last = -2;
    while (sscanf(t, " %15[^= ]=%31s%n", k, v, &n) == 2) {
        int x = atoi(v);
        if (!strcmp(k, "on")) m->on = x;
        else if (!strcmp(k, "team")) m->team = x & 1;
        else if (!strcmp(k, "round")) m->round = x;
        else if (!strcmp(k, "phase")) m->phase = !strcmp(v, "live") ? 1 : !strcmp(v, "inter") ? 2 : !strcmp(v, "over") ? 3 : 0;
        else if (!strcmp(k, "w0")) m->w[0] = x;
        else if (!strcmp(k, "w1")) m->w[1] = x;
        else if (!strcmp(k, "s0")) m->s[0] = x;
        else if (!strcmp(k, "s1")) m->s[1] = x;
        else if (!strcmp(k, "n0")) m->n[0] = x;
        else if (!strcmp(k, "n1")) m->n[1] = x;
        else if (!strcmp(k, "left")) m->left = x;
        else if (!strcmp(k, "target")) m->target = x;
        else if (!strcmp(k, "last")) m->last = x;
        else if (!strcmp(k, "out")) m->out = x;
        else if (!strcmp(k, "win")) m->win = x;
        else if (!strcmp(k, "ended")) m->ended = x;
        t += n;
    }
    m->ok = 1;
}
static void sv_event(uint8_t sub, uint8_t arg) {
    if (g_sv_qn >= (int)(sizeof g_sv_q / sizeof g_sv_q[0])) return;
    if (!++g_sv_seq) g_sv_seq = 1;
    g_sv_q[g_sv_qn].sub = sub; g_sv_q[g_sv_qn].arg = arg; g_sv_q[g_sv_qn].seq = g_sv_seq;
    g_sv_qn++;
}
static int surv_live(void) {
    if (g_no_surv < 0) { FILE *f = exe_side_open("t2r-no-survivors.txt", "r"); g_no_surv = f != NULL; if (f) fclose(f); }
    return !g_no_surv && g_sv.ok && g_sv.on && match_substate() == 6;
}
// respawn_host_hook (spawn picker section): 1 = hold this respawn (a Survivors round is live, or the warm-up before round 1)
static int surv_hold_respawn(void) {
    return surv_live() && !g_sv_ended_sent && g_sv.win < 0 && (g_sv.phase == 0 || g_sv.phase == 1);
}
static int surv_is_host(void) { return *(volatile uint8_t *)VMA(HM_ROLE) == 1; }

// the phase / round changed: banners, the intermission's respawns, the new round's heal
static void sv_transition(const surv_t *old, const surv_t *m) {
    char b[64];
    if (m->phase == 1 && (old->phase != 1 || old->round != m->round)) {           // a round goes live
        snprintf(b, sizeof b, "ROUND %d", m->round);
        ntf_banner(b, 3.0f);
        float hp = local_hp();
        if (hp > 0.0f && g_sv_maxhp > hp) {                                       // the living start the round at full health
            uint64_t v = (uint64_t)g_sv_maxhp;
            dc_call(fnv64("set-player-health"), 1, &v);
            xlog("survivors: round %d - healed %.0f -> %.0f", m->round, (double)hp, (double)g_sv_maxhp);
        }
        xlog("survivors: round %d live - score %d : %d", m->round, m->w[0], m->w[1]);
    }
    if (m->phase == 2 && old->phase != 2) {                                        // a round is decided
        int ours = m->last == m->team, draw = m->last < 0;
        snprintf(b, sizeof b, "%s  %d : %d", draw ? "ROUND DRAWN" : ours ? "ROUND WON" : "ROUND LOST", m->w[m->team], m->w[m->team ^ 1]);
        ntf_banner(b, 4.0f);
        xlog("survivors: round %d %s - score %d : %d", m->round, draw ? "drawn" : ours ? "won" : "lost", m->w[0], m->w[1]);
        if (surv_is_host()) {                                                      // everybody down comes back for the next round
            for (uint32_t s = 0; s < T2R_MAX_PEERS && s < 8; s++) {
                uint8_t *ss = ss_rec(s);
                if (ss && !IsBadReadPtr(ss, 12) && ss[0]) { xlog("survivors: intermission - respawn slot %u", s); respawn_call(s); }
            }
        }
    }
}

static void feature_survivors(void) {
    static uint64_t next_poll, last_ask;
    static int me_dead, dead_round;
    if (g_sv_have) {
        LONG h = g_sv_have;
        if (h == 1) {
            surv_t m;
            sv_parse(g_sv_rep, &m);
            if (g_sv_req[64] && g_sv_qn) memmove(&g_sv_q[0], &g_sv_q[1], sizeof g_sv_q[0] * (size_t)--g_sv_qn);
            if (!g_sv.ok || m.on != g_sv.on) xlog("survivors: server says %s", g_sv_rep);
            if (g_sv.ok && g_sv.on && !m.on) xlog("survivors: ignored on=0 (the match is Survivors)");     // a daemon restart lost the record: play on
            else {
                surv_t old = g_sv;
                g_sv = m;
                if (m.on && old.ok) sv_transition(&old, &m);
            }
            g_sv_tries = 0; g_sv_fail = 0;
        } else {
            g_sv_fail++;
            if (++g_sv_tries >= 3 && !g_sv.ok && srv_alive_within(60000)) { g_sv.ok = 1; g_sv.on = 0; xlog("survivors: no reply from the server - off this match"); }
        }
        InterlockedExchange(&g_sv_have, 0);
    }
    if (match_substate() != 6) {
        if (g_sv_live_frame) {
            g_sv_live_frame = 0; memset(&g_sv, 0, sizeof g_sv); g_sv_qn = 0; g_sv_tries = 0; g_sv_ended_sent = 0;
            me_dead = 0; dead_round = 0; g_sv_maxhp = 0.0f;
        }
        return;
    }
    if (g_no_surv < 0) surv_live();
    if (g_no_surv) return;
    if (!g_sv_live_frame) { g_sv_live_frame = g_t60; next_poll = g_frame; }
    if (g_sv.ok && !g_sv.on) {                       // not a Survivors match (as far as we know): a slow poll, a late record switches us on
        if (g_frame >= next_poll && sv_ask(0, 0, 0)) next_poll = g_frame + 300;
        return;
    }
    if (g_frame >= next_poll || (g_sv_qn && g_sv.ok && g_frame - last_ask >= 20 + 30u * (g_sv_fail > 4 ? 4 : g_sv_fail))) {
        int started = g_sv_qn ? sv_ask(g_sv_q[0].sub, g_sv_q[0].seq, g_sv_q[0].arg) : sv_ask(0, 0, 0);
        if (started) { next_poll = g_frame + 60 + 60 * (g_sv_fail > 5 ? 5 : g_sv_fail); last_ask = g_frame; }
    }
    if (!g_sv.ok || !g_sv.on) return;
    if (!(g_frame % 30)) ui_text("anim-group.scoreBanner.fader.teamPanel.modeLabel", "SURVIVORS");
    {   float hp = local_hp(); if (hp > g_sv_maxhp && hp < 100000.0f) g_sv_maxhp = hp; }
    if (g_sv.win >= 0 && !g_sv_ended_sent) {          // the match is decided: winmm's own match end on every client (the host's copy sends 0x12)
        g_sv_ended_sent = 1;
        char b[64]; snprintf(b, sizeof b, g_sv.win == g_sv.team ? "VICTORY  %d : %d" : "DEFEAT  %d : %d", g_sv.w[g_sv.team], g_sv.w[g_sv.team ^ 1]);
        ntf_banner(b, 5.0f);
        xlog("survivors: team %d takes the match %d : %d - match end", g_sv.win, g_sv.w[0], g_sv.w[1]);
        ((void (*)(int))VMA(0x180062B00))(g_sv.win);
        return;
    }
    if (g_sv_ended_sent || g_sv.ended) return;
    uint8_t *lo = lobby_obj();
    if (lo && !(g_frame % 15) && !IsBadWritePtr(lo + 0x2b84, 0x14)) {
        int32_t *lv = (int32_t *)(lo + 0x2b84);          // both reinforcement pools at 1: winmm never ends the match on a team out of lives
        if (lv[0] != 1 || lv[1] != 1) { static int nl; if (LOGCAP(nl, 20)) xlog("survivors: team lives %d / %d -> 1 / 1", lv[0], lv[1]); lv[0] = 1; lv[1] = 1; }
        float *tm = (float *)(lo + 0x2b8c);              // duration, remaining: the rounds have their own clock (server)
        if (lo[0x2b94] && !lo[0x2ca4] && tm[0] > 0.0f && tm[1] < SURV_CLOCK_FLOOR) {
            float add = SURV_CLOCK_FLOOR + 30.0f - tm[1];
            tm[1] += add; tm[0] += add;
            static int nc; if (LOGCAP(nc, 10)) xlog("survivors: match clock kept running (+%.0f s)", (double)add);
        }
    }
    if (!(g_frame % 10)) {                               // our death this round: reported once
        uint64_t ps = SID_PLAYER;
        uint64_t d = dc_call(0xe93f704f02a9ecd5ULL /* character-is-dead? */, 1, &ps);
        int dead = d != ~0ULL && (d & 0xff);
        if (dead && !me_dead && g_sv.phase == 1 && dead_round != g_sv.round) {
            dead_round = g_sv.round;
            sv_event(1, (uint8_t)g_sv.round);
            xlog("survivors: we died in round %d - out until the next round", g_sv.round);
        }
        me_dead = dead;
    }
}

// status line under the score banner (1280 x 720 virtual screen, nametag font) - from the marker draw hook
static void feature_survivors_draw(void) {
    if (!surv_live() || g_sv_ended_sent || hud_hidden() || g_sv.win >= 0) return;
    int me = g_sv.team, en = me ^ 1;
    char b[96];
    if (g_sv.phase == 0) snprintf(b, sizeof b, "SURVIVORS  -  ROUND 1 STARTS SOON  -  FIRST TO %d", g_sv.target > 0 ? g_sv.target : 4);
    else if (g_sv.phase == 2) snprintf(b, sizeof b, "NEXT ROUND  -  %d : %d", g_sv.w[me], g_sv.w[en]);
    else snprintf(b, sizeof b, "ROUND %d   %d : %d   STANDING %d v %d   %d:%02d", g_sv.round, g_sv.w[me], g_sv.w[en], g_sv.s[me], g_sv.s[en],
                  g_sv.left / 60, g_sv.left % 60);
    int_plain(640.0f, 92.0f, 18.0f, g_sv.out ? 0xff9a9a9aU : 0xffe8e2d0U, b, 1);
    if (g_sv.out && g_sv.phase == 1) int_plain(640.0f, 116.0f, 16.0f, 0xff9a9a9aU, "OUT THIS ROUND - BACK NEXT ROUND", 1);
}
