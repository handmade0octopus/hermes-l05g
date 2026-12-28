
typedef unsigned int u32;
typedef unsigned char u8;
typedef int (*F1)(u32);
typedef int (*F2)(u32, u32);
typedef int (*F4)(u32, u32, u32, u32);
typedef int (*F1P)(u32);
static u32 *get_ft(u32 ftAddr) { return (u32*)ftAddr; }
static int fn_create_mp(u32 ft, u32 out2) { return ((F1P)get_ft(ft)[0])(out2); }
static int fn_send_wh(u32 ft, u32 args) { return ((F1P)get_ft(ft)[1])(args); }
static int fn_read_msg(u32 ft, u32 h, u32 b, u32 m, u32 info) { return ((F4)get_ft(ft)[2])(h,b,m,info); }
static int fn_dp_read(u32 ft, u32 h, u32 b, u32 m, u32 info) { return ((F4)get_ft(ft)[3])(h,b,m,info); }
static void fn_close(u32 ft, u32 h) { if (h) ((F1)get_ft(ft)[4])(h); }
static int fn_sat(u32 ft, u32 h, u32 qfn) { return (int)(((F2)get_ft(ft)[5])(h, qfn)) & 0xffff; }
static int fn_gi(u32 ft, u32 bh, u32 mode, u32 nameP, u32 info) {
    typedef int (*GFn)(u32,u32,u32,u32);
    return ((GFn)get_ft(ft)[6])(bh, mode, nameP, info);
}
static void c_memzero(u32 *p, int n) { for (int i = 0; i < n; i++) p[i] = 0; }
static void c_copybytes(u8 *d, const u8 *s, u32 n) { for (u32 i = 0; i < n; i++) d[i] = s[i]; }


typedef unsigned char u8;
typedef unsigned int u32;
typedef unsigned long long u64;
typedef int (*F_Close)(u32);
typedef int (*F_QHS)(u32, void*);
typedef int (*F_CMP)(u32, u32*, u32*);
typedef int (*F_WM)(u32, u32, u32);
typedef int (*F_RM)(u32, u32, u32*);
typedef int (*F_CM)(u32, u32*);
typedef int (*F_DM)(u32);
typedef int (*F_AM)(u32, u32, u32*, u32, u32*, u32*, u32*);
typedef int (*F_GM)(u32, u32, u32*, u32*, u32*, u32*);
typedef int (*F_S7)(int,int,int,int,int,int,int);
typedef int (*F_RD)(u32, u32, u32, u32*);
typedef int (*F_CDP)(u32, u32*, u32*);
typedef int (*F_WD)(u32, u32, u32*, u32);

__attribute__((always_inline)) static inline u64 mono_ms(u32 sys7) {
    u32 ts[4]; ts[0]=0; ts[1]=0; ts[2]=0; ts[3]=0;
    ((F_S7)sys7)(263, 1, (int)ts, 0, 0, 0, 0);
    return (u64)ts[0] * 1000u + (u64)(ts[1] / 1000000u);
}
__attribute__((always_inline)) static inline u32 my_qhs(u32 mt, u32 h) {
    u32 st[4]; st[0]=0; st[1]=0; st[2]=0; st[3]=0;
    if (!h) return 0xffffffffu;
    int r = ((F_QHS)((u32*)mt)[4])(h, st);
    if (r != 0) return 0xffffffffu;
    return st[0];
}
__attribute__((always_inline)) static inline int my_send(u32 mt, u32 hPipe, u32 src, u32 len, u32 handles, u32 nh) {
    u32 mh = 0;
    int r = ((F_CM)((u32*)mt)[9])(0, &mh);
    if (r != 0 || !mh) return -100 - r;
    u32 opt[2]; opt[0] = 8; opt[1] = 1;
    u32 buf = 0, bsz = 0;
    r = ((F_AM)((u32*)mt)[12])(mh, len, nh ? (u32*)handles : (u32*)0, nh, opt, &buf, &bsz);
    if (r != 0 || !buf) { ((F_DM)((u32*)mt)[10])(mh); return -200 - r; }
    for (u32 i = 0; i < bsz; i++) ((u8*)buf)[i] = (i < len) ? ((u8*)src)[i] : 0;
    r = ((F_WM)((u32*)mt)[6])(hPipe, mh, 0);
    if (r != 0) { ((F_DM)((u32*)mt)[10])(mh); return -300 - r; }
    return 1;
}
__attribute__((always_inline)) static inline int read_one_full(u32 mt, u32 hPipe, u32 outBuf, u32 outH, u32 outNh) {
    u32 st[4]; st[0]=0; st[1]=0; st[2]=0; st[3]=0;
    int r = ((F_QHS)((u32*)mt)[4])(hPipe, st);
    if (r != 0 || !(st[0] & 1)) return 0;
    u32 mh = 0;
    r = ((F_RM)((u32*)mt)[7])(hPipe, 0, &mh);
    if (r != 0 || !mh) return -50;
    u32 buf = 0, nb = 0, nh2 = 16;
    u32 hArr[16];
    for (int i = 0; i < 16; i++) hArr[i] = 0;
    int gr = ((F_GM)((u32*)mt)[13])(mh, 0, &buf, &nb, hArr, &nh2);
    if (gr != 0) { ((F_DM)((u32*)mt)[10])(mh); return -60 - gr; }
    for (u32 i = 0; i < nb && i < 1024; i++) ((u8*)outBuf)[i] = ((u8*)buf)[i];
    for (int i = 0; i < 16; i++) ((u32*)outH)[i] = hArr[i];
    *(u32*)outNh = nh2;
    ((F_DM)((u32*)mt)[10])(mh);
    return (int)nb;
}

int qt_connect(u32 cfgAddr) {
    u32 *cfg = (u32*)cfgAddr;
    u32 mt = cfg[0], sys7 = cfg[1], *res = (u32*)cfg[3];
    u32 hQTC = cfg[4], cmsg = cfg[5], clen = cfg[6];
    u32 outB = cfg[2], outH = outB + 0x1000, nhSlot = outB + 0x1100;
    res[0] = my_qhs(mt, hQTC);
    u32 hA = 0, hB = 0;
    ((F_CMP)((u32*)mt)[5])(0, &hA, &hB);
    u32 hs[1]; hs[0] = hB;
    int sr = my_send(mt, hQTC, cmsg, clen, (u32)hs, 1);
    res[1] = sr;
    if (sr == 1) hB = 0;
    res[2] = hA;
    if (sr != 1) {
        if (hA) ((F_Close)((u32*)mt)[3])(hA);
        return 1;
    }
    u64 t0 = mono_ms(sys7);
    u32 gotOrd = 0xffffffffu, hQT = 0, hQCr = 0;
    while (mono_ms(sys7) - t0 < 6000u) {
        int nb = read_one_full(mt, hA, outB, outH, nhSlot);
        if (nb > 0) {
            u32 hdrNb = *(u32*)outB;
            u32 ord = *(u32*)(outB + 12);
            u32 nh = *(u32*)nhSlot;
            res[3] = nb; res[4] = ord; res[5] = nh;
            if (ord == 0 && nb >= 44) {
                u32 P = outB + hdrNb;
                u32 tidx = *(u32*)(P + 8);
                u32 cidx = *(u32*)(P + 16);
                if (tidx < nh && tidx < 16) hQT = ((u32*)outH)[tidx];
                if (cidx < nh && cidx < 16) hQCr = ((u32*)outH)[cidx];
                gotOrd = 0;
                break;
            } else { gotOrd = ord; break; }
        }
        for (volatile u32 z = 0; z < 2000; z++) __asm__ volatile("" ::: "memory");
    }
    res[6] = gotOrd; res[7] = hQT; res[8] = hQCr; res[9] = hQT ? my_qhs(mt, hQT) : 0xffffffffu;
    u32 nh = *(u32*)nhSlot; if (nh > 16) nh = 16;
    for (u32 i = 0; i < nh; i++) {
        u32 hh = ((u32*)outH)[i];
        if (hh && hh != hQT && hh != hQCr) ((F_Close)((u32*)mt)[3])(hh);
    }
    if (!hQT && hA) ((F_Close)((u32*)mt)[3])(hA);
    return 1;
}

int make_out_n(u32 cfgAddr) {
    u32 *cfg = (u32*)cfgAddr;
    u32 mt = cfg[0], hQT = cfg[2], csMsg = cfg[3], csLen = cfg[4], n = cfg[5];
    u32 *prods = (u32*)cfg[6], *res = (u32*)cfg[7];
    u32 okN = 0, failN = 0;
    for (u32 i = 0; i < n; i++) {
        u32 prod = 0, cons = 0;
        u32 dopt[4]; dopt[0] = 16; dopt[1] = 0; dopt[2] = 1; dopt[3] = 65536;
        int rCd = ((F_CDP)((u32*)mt)[17])((u32)dopt, &prod, &cons);
        if (rCd == 0 && prod && cons) {
            u32 hs[1]; hs[0] = cons;
            int sr = my_send(mt, hQT, csMsg, csLen, (u32)hs, 1);
            if (sr == 1) { cons = 0; okN++; } else failN++;
        } else failN++;
        if (cons) ((F_Close)((u32*)mt)[3])(cons);
        prods[i] = prod;
    }
    res[0] = okN; res[1] = failN;
    return 1;
}


int drain_qt_c(u32 cfgAddr) {
    u32 *cfg = (u32*)cfgAddr;
    u32 mt = cfg[0], hQT = cfg[1], tmpB = cfg[2], tmpH = cfg[3], tmpN = cfg[4];
    u32 cnt = 0;
    for (int it = 0; it < 300; it++) {
        int nb = read_one_full(mt, hQT, tmpB, tmpH, tmpN);
        if (nb <= 0) break;
        cnt++;
        u32 nh = *(u32*)tmpN; if (nh > 16) nh = 16;
        for (u32 i = 0; i < nh; i++) { u32 h = ((u32*)tmpH)[i]; if (h) ((F_Close)((u32*)mt)[3])(h); }
    }
    *(u32*)cfg[5] = cnt;
    return 1;
}


int gacc_beacon(u32 cfgAddr) {
    u32 *cfg = (u32*)cfgAddr;
    u32 mt = cfg[0], sys7 = cfg[1], hQT = cfg[2], stAddr = cfg[9];
    u32 tmpBuf = cfg[10], tmpH = cfg[11], tmpNh = cfg[12];
    u32 *st = (u32*)stAddr, *gp = (u32*)cfg[8];
    u32 dgPre = cfg[14], dgPost = cfg[15], dgLen = cfg[16];
    for (u32 i = 0; i < cfg[5]; i++) {
        u32 prod = 0, cons = 0;
        u32 dopt[4]; dopt[0] = 16; dopt[1] = 0; dopt[2] = 1; dopt[3] = 65536;
        int rCd = ((F_CDP)((u32*)mt)[17])((u32)dopt, &prod, &cons);
        if (rCd == 0 && prod && cons) {
            u32 hs[1]; hs[0] = cons;
            int sr = my_send(mt, hQT, cfg[3], cfg[4], (u32)hs, 1);
            if (sr == 1) cons = 0;
            if (cons) ((F_Close)((u32*)mt)[3])(cons);
            gp[i] = prod;
        } else {
            if (prod) ((F_Close)((u32*)mt)[3])(prod);
            if (cons) ((F_Close)((u32*)mt)[3])(cons);
            gp[i] = 0;
        }
    }
    // DG_PRE -> AcceptUni -> DG_POST all on hQT
    st[31] = (u32)my_send(mt, hQT, dgPre, dgLen, 0, 0);
    int srAU = my_send(mt, hQT, cfg[6], cfg[7], 0, 0);
    st[31] = (st[31] << 16) ^ (u32)srAU;
    int srDG2 = my_send(mt, hQT, dgPost, dgLen, 0, 0);
    st[31] = (st[31] & 0xffff0000u) | (u32)(srDG2 & 0xffff);
    u64 ta = mono_ms(sys7);
    int gotAcc = 0;
    while (mono_ms(sys7) - ta < (u64)cfg[13] && !gotAcc) {
        int nb = read_one_full(mt, hQT, tmpBuf, tmpH, tmpNh);
        if (nb <= 0) continue;
        st[6]++;
        u32 hdrNb = *(u32*)tmpBuf;
        u32 ord = *(u32*)(tmpBuf + 12);
        u32 flags = *(u32*)(tmpBuf + 16);
        u32 nh = *(u32*)tmpNh; if (nh > 16) nh = 16;
        int kept = -1;
        if (ord == 3 && (flags & 2) && nb >= hdrNb + 16) {
            u32 P = tmpBuf + hdrNb;
            u32 sid = *(u32*)(P + 8);
            u32 hidx = *(u32*)(P + 12);
            if (hidx < nh) {
                kept = (int)hidx;
                if (st[4]) ((F_Close)((u32*)mt)[3])(st[4]);
                st[4] = ((u32*)tmpH)[hidx];
                st[3] = sid; st[2] = 1;
                gotAcc = 1;
            }
        } else if (ord == 1 && (flags & 2) && nb >= hdrNb + 16) {
            u32 P = tmpBuf + hdrNb;
            u32 idx = st[1];
            st[1] = idx + 1;
            if (idx < 32) st[32 + idx] = *(u32*)(P + 12);
        }
        for (u32 i = 0; i < nh; i++) {
            u32 hh = ((u32*)tmpH)[i];
            if (hh && (int)i != kept) ((F_Close)((u32*)mt)[3])(hh);
        }
    }
    st[28] = my_qhs(mt, hQT);
    st[30] = (u32)(mono_ms(sys7) - ta);
    return 1;
}

int write_slices_once(u32 cfgAddr) {
    u32 *cfg = (u32*)cfgAddr;
    u32 mt = cfg[0], *prods = (u32*)cfg[1], n = cfg[2], braw = cfg[3], len = cfg[4], *res = (u32*)cfg[5];
    u32 okN = 0, badN = 0, sumW = 0, lastRr = 0;
    for (u32 i = 0; i < n; i++) {
        u32 num = len;
        u32 wopt[2]; wopt[0] = 8; wopt[1] = 0;
        int rr = ((F_WD)((u32*)mt)[18])(prods[i], braw, &num, (u32)wopt);
        lastRr = (u32)rr;
        if (rr == 0 && num == len) okN++; else badN++;
        sumW += num;
    }
    res[0] = okN; res[1] = badN; res[2] = sumW; res[3] = lastRr;
    return 1;
}

// guard_accept: [0]=mt, [1]=sys7, [2]=hQT, [3]=msgCS, [4]=csLen, [5]=nGuard, [6]=msgAU, [7]=auLen, [8]=gpOut, [9]=st, [10]=tmpBuf, [11]=tmpH, [12]=tmpNh, [13]=waitMs
int guard_accept(u32 cfgAddr) {
    u32 *cfg = (u32*)cfgAddr;
    u32 mt = cfg[0], sys7 = cfg[1], hQT = cfg[2], stAddr = cfg[9];
    u32 tmpBuf = cfg[10], tmpH = cfg[11], tmpNh = cfg[12];
    u32 *st = (u32*)stAddr, *gp = (u32*)cfg[8];
    for (u32 i = 0; i < cfg[5]; i++) {
        u32 prod = 0, cons = 0;
        u32 dopt[4]; dopt[0] = 16; dopt[1] = 0; dopt[2] = 1; dopt[3] = 65536;
        int rCd = ((F_CDP)((u32*)mt)[17])((u32)dopt, &prod, &cons);
        if (rCd == 0 && prod && cons) {
            u32 hs[1]; hs[0] = cons;
            int sr = my_send(mt, hQT, cfg[3], cfg[4], (u32)hs, 1);
            if (sr == 1) cons = 0;
            if (cons) ((F_Close)((u32*)mt)[3])(cons);
            gp[i] = prod;
        } else {
            if (prod) ((F_Close)((u32*)mt)[3])(prod);
            if (cons) ((F_Close)((u32*)mt)[3])(cons);
            gp[i] = 0;
        }
    }
    my_send(mt, hQT, cfg[6], cfg[7], 0, 0);
    u64 ta = mono_ms(sys7);
    int gotAcc = 0;
    while (mono_ms(sys7) - ta < (u64)cfg[13] && !gotAcc) {
        int nb = read_one_full(mt, hQT, tmpBuf, tmpH, tmpNh);
        if (nb <= 0) continue;
        st[6]++;
        u32 hdrNb = *(u32*)tmpBuf;
        u32 ord = *(u32*)(tmpBuf + 12);
        u32 flags = *(u32*)(tmpBuf + 16);
        u32 nh = *(u32*)tmpNh; if (nh > 16) nh = 16;
        int kept = -1;
        if (ord == 3 && (flags & 2) && nb >= hdrNb + 16) {
            u32 P = tmpBuf + hdrNb;
            u32 sid = *(u32*)(P + 8);
            u32 hidx = *(u32*)(P + 12);
            if (hidx < nh) {
                kept = (int)hidx;
                if (st[4]) ((F_Close)((u32*)mt)[3])(st[4]);
                st[4] = ((u32*)tmpH)[hidx];
                st[3] = sid; st[2] = 1;
                gotAcc = 1;
            }
        } else if (ord == 1 && (flags & 2) && nb >= hdrNb + 16) {
            u32 P = tmpBuf + hdrNb;
            u32 idx = st[1];
            st[1] = idx + 1;
            if (idx < 32) st[32 + idx] = *(u32*)(P + 12);
        }
        for (u32 i = 0; i < nh; i++) {
            u32 hh = ((u32*)tmpH)[i];
            if (hh && (int)i != kept) ((F_Close)((u32*)mt)[3])(hh);
        }
    }
    st[28] = my_qhs(mt, hQT);
    st[30] = (u32)(mono_ms(sys7) - ta);
    return 1;
}

int read_pipe_step(u32 cfgAddr) {
    u32 *cfg = (u32*)cfgAddr;
    u32 mt = cfg[0], stAddr = cfg[1], dst = cfg[2];
    u32 *st = (u32*)stAddr;
    u32 hR = st[4];
    if (!hR) { st[30] = 0; st[9] = 0xeeee; st[10] = 0; return 1; }
    u32 ropt[2]; ropt[0] = 8; ropt[1] = 0;
    u32 num = 256;
    int rr = ((F_RD)((u32*)mt)[21])(hR, (u32)ropt, dst, &num);
    st[9] = (u32)rr; st[10] = num;
    if (rr == 0 && num > 0) {
        u32 toCopy = num < 64 ? num : 64;
        u8 *d = (u8*)(st + 11);
        for (u32 i = 0; i < 64; i++) d[i] = (i < toCopy) ? ((u8*)dst)[i] : 0;
        ((F_Close)((u32*)mt)[3])(hR);
        st[4] = 0; st[30] = 0;
    } else {
        u32 tries = st[30] + 1;
        if (tries >= 15 || rr == 9) {
            ((F_Close)((u32*)mt)[3])(hR);
            st[4] = 0; st[30] = 0;
        } else st[30] = tries;
    }
    return 1;
}
