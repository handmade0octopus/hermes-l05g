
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


typedef unsigned long long u64;
typedef unsigned short u16;
typedef unsigned short u16;

typedef int (*F_Close)(u32);
typedef int (*F_QHS)(u32, void*);
typedef int (*F_CMP)(u32, u32*, u32*);
typedef int (*F_WM)(u32, u32, u32);
typedef int (*F_RM)(u32, u32, u32*);
typedef int (*F_CM)(u32, u32*);
typedef int (*F_DM)(u32);
typedef int (*F_AM)(u32, u32, u32*, u32, u32*, u32*, u32*);
typedef int (*F_GM)(u32, u32, u32*, u32*, u32*, u32*);
typedef int (*F_CDP)(u32*, u32*, u32*);
typedef int (*F_WD)(u32, void*, u32*, u32*);
typedef int (*F_RD)(u32, u32*, void*, u32*);
typedef int (*F_SYS7)(int, int, int, int, int, int, int);

__attribute__((always_inline)) static inline void c_msleep(u32 sys7addr, u32 ms) {
    volatile u32 n = ms * 25000u;
    while (n--) { __asm__ volatile("" ::: "memory"); }
}

__attribute__((always_inline)) static inline u32 c_qhs(u32 mt, u32 h) {
    u32 st[2];
    st[0] = 0; st[1] = 0;
    if (!h) return 0xffffffffu;
    int r = ((F_QHS)((u32*)mt)[4])(h, st);
    if (r != 0) return 0x80000000u | (u32)(-r);
    return st[0];
}

__attribute__((always_inline)) static inline int c_send_raw(u32 mt, u32 hPipe, u32 msgAddr, u32 msgLen, u32 handlesAddr, u32 nH) {
    u32 mh = 0;
    int r = ((F_CM)((u32*)mt)[9])(0, &mh);
    if (r != 0 || !mh) return -100 - r;
    u32 opt[2]; opt[0] = 8; opt[1] = 1;
    u32 buf = 0, bufSize = 0;
    r = ((F_AM)((u32*)mt)[12])(mh, msgLen, nH ? (u32*)handlesAddr : (u32*)0, nH, opt, &buf, &bufSize);
    if (r != 0 || !buf) {
        ((F_DM)((u32*)mt)[10])(mh);
        return -200 - r;
    }
    u8 *d = (u8*)buf;
    u8 *s = (u8*)msgAddr;
    u32 lim = msgLen < bufSize ? msgLen : bufSize;
    for (u32 i = 0; i < bufSize; i++) d[i] = (i < lim) ? s[i] : 0;
    r = ((F_WM)((u32*)mt)[6])(hPipe, mh, 0);
    if (r != 0) return -300 - r;
    return 1;
}

// outInfo: [0]=nb, [1]=nh_extracted, [2]=nh_total, [3]=st0
__attribute__((always_inline)) static inline int c_read_msg(u32 mt, u32 hPipe, u32 outBuf, u32 maxBytes, u32 outHandlesAddr, u32 outInfoAddr) {
    u32 *oi = (u32*)outInfoAddr;
    u32 st[2]; st[0] = 0; st[1] = 0;
    if (!hPipe) return -1;
    int r = ((F_QHS)((u32*)mt)[4])(hPipe, st);
    oi[3] = st[0];
    if (r != 0) { oi[0] = 0; return -2 - r; }
    if (!(st[0] & 1)) return 0;
    u32 mh = 0;
    r = ((F_RM)((u32*)mt)[7])(hPipe, 0, &mh);
    if (r != 0 || !mh) { oi[0] = (u32)r; return -50; }
    u32 buf = 0, nb = 0, nh = 0;
    r = ((F_GM)((u32*)mt)[13])(mh, 0, &buf, &nb, 0, &nh);
    u32 hArr[32];
    for (int i = 0; i < 32; i++) hArr[i] = 0;
    u32 buf2 = 0, nb2 = 0, nh2 = 32;
    int gr2 = ((F_GM)((u32*)mt)[13])(mh, 0, &buf2, &nb2, hArr, &nh2);
    oi[4] = (u32)r;
    oi[5] = nh;
    oi[6] = (u32)gr2;
    u32 srcB = (gr2 == 0 && buf2) ? buf2 : buf;
    u32 srcN = (gr2 == 0 && buf2) ? nb2 : nb;
    u32 n = srcN > maxBytes ? maxBytes : srcN;
    u8 *dst = (u8*)outBuf;
    u8 *src = (u8*)srcB;
    for (u32 i = 0; i < n; i++) dst[i] = src[i];
    u32 *oh = (u32*)outHandlesAddr;
    for (u32 i = 0; i < 32; i++) oh[i] = hArr[i];
    oi[0] = srcN;
    oi[1] = (gr2 == 0) ? nh2 : 0;
    oi[2] = nh;
    ((F_DM)((u32*)mt)[10])(mh);
    return 1;
}

__attribute__((always_inline)) static inline void c_copy(u32 dst, u32 src, u32 n) {
    u8 *d = (u8*)dst; u8 *s = (u8*)src;
    for (u32 i = 0; i < n; i++) d[i] = s[i];
}

__attribute__((always_inline)) static inline void c_zero(u32 dst, u32 n) {
    u8 *d = (u8*)dst;
    for (u32 i = 0; i < n; i++) d[i] = 0;
}

__attribute__((always_inline)) static inline int c_wait_msg(u32 mt, u32 sys7, u32 hPipe, u32 outBuf, u32 maxBytes, u32 outH, u32 oi, u32 timeoutMs) {
    u32 waited = 0;
    while (waited <= timeoutMs) {
        int r = c_read_msg(mt, hPipe, outBuf, maxBytes, outH, oi);
        if (r != 0) return r;
        u32 st = c_qhs(mt, hPipe);
        if ((st & 4) || (st & 0x80000000u)) { ((u32*)oi)[3] = st; return -900; }
        c_msleep(sys7, 5);
        waited += 5;
    }
    return 0;
}

int do_ul_send(u32 cfgAddr) {
    u32 *cfg = (u32*)cfgAddr;
    u32 mt = cfg[0], sys7 = cfg[1];
    u32 *res = (u32*)cfg[3];
    u32 hULF = cfg[4], tpl = cfg[5];
    u32 scr = cfg[6];
    u32 nSend = cfg[7];
    u32 okS = 0;
    for (u32 i = 0; i < nSend && i < 8; i++) {
        u32 lO = 0, lB = 0, cO = 0, cB = 0;
        ((F_CMP)((u32*)mt)[5])(0, &lO, &lB);
        ((F_CMP)((u32*)mt)[5])(0, &cO, &cB);
        u32 mOff = ((u32*)(tpl + 8 + i*8))[0];
        u32 mLen = ((u32*)(tpl + 8 + i*8))[1];
        c_copy(scr, tpl + mOff, mLen);
        u32 hs[2]; hs[0] = lB; hs[1] = cB;
        int sr = c_send_raw(mt, hULF, scr, mLen, (u32)hs, 2);
        if (sr == 1) okS++;
        res[16 + i*2] = lO;
        res[16 + i*2 + 1] = cO;
    }
    res[0] = okS;
    res[1] = c_qhs(mt, hULF);
    return 1;
}
