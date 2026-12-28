#!/usr/bin/env python3
"""Rebuild and verify precomputed artifacts in l05g_root_lib/data/ from csrc/ sources.

Artifacts rebuilt from our own sources (byte-for-byte --check):
  - px_code.bin, px_offs.json      <- csrc/payload_qt.c
  - ul_code.bin, ul_offs.json      <- csrc/ul_send.c
  - ckit_v5_kit.js                 <- csrc/ckit_v5.c + csrc/sys_arm.S + csrc/ckit.ld
  - js_kit.js                      <- csrc/kit.S

Non-code numeric data:
  - vt_strict.bin                  <- array of uint32 RVAs of vtable slots (pure numbers,
                                      no code bytes). Can be regenerated with
                                      --rel-slots-pkl <path to R_ARM_RELATIVE dict>.

Usage:
  python3 rebuild_data.py --check          # verifies committed files match rebuild (default)
  python3 rebuild_data.py --write          # writes rebuilt files into l05g_root_lib/data/

Requires cross-binutils gcc/as/ld/objcopy (install: sudo apt-get install gcc-arm-linux-gnueabihf).
Never leaves .o or .elf files inside the repository.
"""
import json
import os
import pickle
import struct
import subprocess
import sys
import tempfile

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
LIB_DIR = os.path.join(PKG_DIR, 'l05g_root_lib')
DATA_DIR = os.path.join(LIB_DIR, 'data')
CSRC_DIR = os.path.join(PKG_DIR, 'csrc')

sys.path.insert(0, LIB_DIR)
from ckit_kit_gen import find_tool  # noqa: E402


def compile_flat_thumb(c_path, td, cross_gcc=None):
    gcc = find_tool('arm-linux-gnueabihf-gcc', cross_gcc)
    objcopy = find_tool('arm-linux-gnueabihf-objcopy')
    readelf = find_tool('arm-linux-gnueabihf-readelf')
    opath = os.path.join(td, os.path.basename(c_path) + '.o')
    bpath = os.path.join(td, os.path.basename(c_path) + '.bin')
    subprocess.check_call([
        gcc, '-mthumb', '-O2', '-fno-builtin', '-fno-stack-protector', '-ffreestanding', '-nostdlib',
        '-fomit-frame-pointer', '-fno-pic', '-fno-common', '-c', c_path, '-o', opath,
    ], stderr=subprocess.PIPE)
    rel = subprocess.check_output([readelf, '-r', opath]).decode()
    if 'no relocations' not in rel.lower() and 'There are no relocations' not in rel:
        raise RuntimeError('Relocations present in %s:\n%s' % (c_path, rel))
    subprocess.check_call([objcopy, '-O', 'binary', '-j', '.text', opath, bpath])
    blob = open(bpath, 'rb').read()
    while len(blob) % 8:
        blob += b'\x00'
    if blob[:4] == b'\x7fELF' or len(blob) >= 0x10000:
        raise RuntimeError('Invalid flat payload from %s (size=%d)' % (c_path, len(blob)))

    nm = find_tool('arm-linux-gnueabihf-nm')
    out = subprocess.check_output([nm, '-n', opath]).decode()
    offs = {}
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 3 and p[1] in ('T', 't'):
            offs[p[2]] = int(p[0], 16)
    return blob, offs


def build_js_kit_from_s(kit_s_path, td):
    as_bin = find_tool('arm-linux-gnueabihf-as')
    ld_bin = find_tool('arm-linux-gnueabihf-ld')
    objcopy = find_tool('arm-linux-gnueabihf-objcopy')
    nm = find_tool('arm-linux-gnueabihf-nm')

    asm_text = open(kit_s_path).read()
    s_path = os.path.join(td, 'kit.s')
    o_path = os.path.join(td, 'kit.o')
    l_path = os.path.join(td, 'kit.elf')
    b_path = os.path.join(td, 'kit.bin')
    with open(s_path, 'w') as f:
        f.write('.syntax unified\n.arm\n.text\n.align 2\n' + asm_text)
    subprocess.check_call([as_bin, '-o', o_path, s_path], stderr=subprocess.PIPE)
    subprocess.check_call([ld_bin, '-Ttext=0', '--entry=0', '-o', l_path, o_path], stderr=subprocess.PIPE)
    subprocess.check_call([objcopy, '-O', 'binary', '-j', '.text', l_path, b_path])
    b = open(b_path, 'rb').read()
    assert len(b) % 4 == 0
    words = [struct.unpack('<I', b[i:i + 4])[0] for i in range(0, len(b), 4)]
    syms = {}
    for line in subprocess.check_output([nm, l_path]).decode().splitlines():
        p = line.split()
        if len(p) >= 3:
            syms[p[2]] = int(p[0], 16)

    out = []
    out.append('var KIT_WORDS = [' + ','.join(str(w) for w in words) + '];')
    out.append('function installKit() {')
    out.append('  for (var i = 0; i < KIT_WORDS.length; i++) w32((MEM + i*4) >>> 0, KIT_WORDS[i]);')
    out.append(f'  w32((MEM + {syms["lit_cnt_addr"]}) >>> 0, (MEM + 0x40000) >>> 0);')
    out.append(f'  w32((MEM + {syms["lit_runs_addr"]}) >>> 0, (MEM + 0x40400) >>> 0);')
    out.append(f'  w32((MEM + {syms["lit_vec_addr"]}) >>> 0, (MEM + 0x41000) >>> 0);')
    out.append('  var pf = (MEM + 0x41400) >>> 0;')
    out.append('  var pr = sysCall(359, pf, 0, 0, 0, 0, 0);')
    out.append('  if (pr !== 0) { report("pipe-fail", "pr=" + pr); return -1; }')
    out.append('  var pipeRd = r32(pf) >>> 0, pipeWr = r32((pf+4)>>>0) >>> 0;')
    out.append('  sysCall(221, pipeWr, 4, 0x800, 0, 0, 0);')
    out.append('  window.__pipeRd = pipeRd; window.__pipeWr = pipeWr;')
    out.append(f'  w32((MEM + {syms["lit_pipe_wr"]}) >>> 0, pipeWr); w32((MEM + {syms["lit_pipe_rd"]}) >>> 0, pipeRd); w32((MEM + {syms["lit_page_buf"]}) >>> 0, (MEM + 0x60000) >>> 0);')
    out.append('  return 0;')
    out.append('}')
    out.append('function getMappedRunsNative() {')
    out.append('  var fn = (MEM + ' + str(syms['map_runs']) + ') >>> 0;')
    out.append('  var cnt = callArm(fn, 0x10000, 0xf0000000, 0, 0);')
    out.append('  var runs = [];')
    out.append('  for (var i = 0; i < cnt; i++) {')
    out.append('    var p = (MEM + 0x40400 + i*8) >>> 0;')
    out.append('    runs.push([r32(p) >>> 0, r32((p+4) >>> 0) >>> 0]);')
    out.append('  }')
    out.append('  return runs;')
    out.append('}')
    out.append('function pipeScanRuns(runs, patBytes, maxOut) {')
    out.append('  var rp = (MEM + 0x42000) >>> 0;')
    out.append('  for (var i = 0; i < runs.length; i++) { w32((rp + i*8)>>>0, runs[i][0]>>>0); w32((rp + i*8 + 4)>>>0, runs[i][1]>>>0); }')
    out.append('  var nptr = (MEM + 0x19000) >>> 0;')
    out.append('  for (var i = 0; i < patBytes.length; i++) {')
    out.append('    var a = (nptr + i) >>> 0, al = a & ~3, sh = (a & 3) * 8;')
    out.append('    w32(al, ((r32(al) & ~(0xff << sh)) | ((patBytes[i] & 0xff) << sh)) >>> 0);')
    out.append('  }')
    out.append('  for (var k = patBytes.length; k < ((patBytes.length + 3) & ~3); k++) { var a2 = (nptr+k)>>>0, al2=a2&~3, sh2=(a2&3)*8; w32(al2, (r32(al2) & ~(0xff<<sh2))>>>0); }')
    out.append('  var outPtr = (MEM + 0x80000) >>> 0;')
    out.append('  var fn = (MEM + ' + str(syms['pipe_scan']) + ') >>> 0;')
    out.append('  var cnt = callArm(fn, rp, runs.length, nptr, patBytes.length, outPtr, maxOut);')
    out.append('  var res = [];')
    out.append('  for (var j = 0; j < cnt; j++) res.push(r32((outPtr + j*4) >>> 0) >>> 0);')
    out.append('  return res;')
    out.append('}')
    out.append('function pipeReadWindow(src, len) {')
    out.append('  var dst = (MEM + 0x60000) >>> 0;')
    out.append('  var wr = sysCall(4, window.__pipeWr, src >>> 0, len, 0, 0, 0);')
    out.append('  if (wr <= 0) return -1;')
    out.append('  var rd = sysCall(3, window.__pipeRd, dst, wr, 0, 0, 0);')
    out.append('  return rd > 0 ? dst : -1;')
    out.append('}')
    out.append('function safeReadBytes(addr, n) {')
    out.append('  var out = [];')
    out.append('  var pageBuf = (MEM + 0x60000) >>> 0;')
    out.append('  var off = 0;')
    out.append('  while (off < n) {')
    out.append('    var chunk = Math.min(4096, n - off);')
    out.append('    var wr = sysCall(4, window.__pipeWr, (addr + off) >>> 0, chunk, 0, 0, 0);')
    out.append('    if (wr <= 0) { if (wr < 0) break; for (var z = 0; z < chunk; z++) out.push(0); off += chunk; continue; }')
    out.append('    var rd = sysCall(3, window.__pipeRd, pageBuf, wr, 0, 0, 0);')
    out.append('    for (var i = 0; i < rd; i++) { var a = (pageBuf + i) >>> 0; out.push((r32(a & ~3) >>> ((a & 3) * 8)) & 0xff); }')
    out.append('    off += wr;')
    out.append('  }')
    out.append('  return out;')
    out.append('}')
    out.append('function safeReadStr(addr, maxLen) {')
    out.append('  var b = safeReadBytes(addr, maxLen);')
    out.append('  var s = "";')
    out.append('  for (var i = 0; i < b.length; i++) { if (b[i] === 0) break; s += String.fromCharCode(b[i]); }')
    out.append('  return s;')
    out.append('}')
    out.append('function strToBytes(s) { var b=[]; for (var i=0;i<s.length;i++) b.push(s.charCodeAt(i)&0xff); return b; }')
    return '\n'.join(out) + '\n'


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    write_mode = '--write' in argv
    cross_gcc = None
    rel_pkl = None
    for i, a in enumerate(argv):
        if a == '--cross-gcc' and i + 1 < len(argv):
            cross_gcc = argv[i + 1]
        if a == '--rel-slots-pkl' and i + 1 < len(argv):
            rel_pkl = argv[i + 1]

    ok = True
    with tempfile.TemporaryDirectory(prefix='l05g_rebuild_') as td:
        items = []
        px_b, px_o = compile_flat_thumb(os.path.join(CSRC_DIR, 'payload_qt.c'), td, cross_gcc)
        items.append(('px_code.bin', px_b))
        items.append(('px_offs.json', (json.dumps(px_o, indent=2, sort_keys=True) + '\n').encode()))

        ul_b, ul_o = compile_flat_thumb(os.path.join(CSRC_DIR, 'ul_send.c'), td, cross_gcc)
        items.append(('ul_code.bin', ul_b))
        items.append(('ul_offs.json', (json.dumps(ul_o, indent=2, sort_keys=True) + '\n').encode()))

        from ckit_kit_gen import build_ckit_js
        ckit_js = build_ckit_js(
            os.path.join(CSRC_DIR, 'ckit_v5.c'),
            os.path.join(CSRC_DIR, 'sys_arm.S'),
            os.path.join(CSRC_DIR, 'ckit.ld'),
            cross_gcc=cross_gcc,
        ).encode()
        items.append(('ckit_v5_kit.js', ckit_js))

        kit_js = build_js_kit_from_s(os.path.join(CSRC_DIR, 'kit.S'), td).encode()
        items.append(('js_kit.js', kit_js))

        if rel_pkl:
            rs_all = pickle.load(open(rel_pkl, 'rb'))
            rs = {k: v for k, v in rs_all.items() if isinstance(k, int) and isinstance(v, int)}
            vt = sorted(set(
                k for k in rs
                if 0x36aa2a0 <= k <= 0x38ffd54 and (k - 4) not in rs
                and 0x75e001 <= rs.get(k, 0) <= 0x36a56c1 and 0x75e001 <= rs.get(k + 4, 0) <= 0x36a56c1
            ))
            items.append(('vt_strict.bin', struct.pack('<%dI' % len(vt), *vt)))

        for name, content in items:
            assert content[:4] != b'\x7fELF', name + ' starts with ELF magic'
            p = os.path.join(DATA_DIR, name)
            if write_mode:
                open(p, 'wb').write(content)
                print('wrote %s (%d B)' % (name, len(content)))
            else:
                cur = open(p, 'rb').read() if os.path.exists(p) else None
                same = (cur == content)
                print('%s: %s (%d B)' % (name, 'MATCH' if same else 'MISMATCH', len(content)))
                if not same:
                    ok = False
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
