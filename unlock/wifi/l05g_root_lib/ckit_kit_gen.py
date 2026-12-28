#!/usr/bin/env python3
"""Compiles csrc/ckit_v5.c + csrc/sys_arm.S + csrc/ckit.ld into the loadCKit JS text.

Uses a temporary build directory outside the repository and deletes all object/ELF
intermediates automatically. Only our own C/assembly code is compiled.
"""
import os
import re
import shutil
import struct
import subprocess
import tempfile


def find_tool(name, explicit=None):
    if explicit:
        p = shutil.which(explicit) if os.path.basename(explicit) == explicit else explicit
        if p and os.path.isfile(p):
            return p
        raise RuntimeError('Tool not found: %s' % explicit)
    for cand in (name, name.replace('arm-linux-gnueabihf-', 'arm-linux-gnueabi-')):
        p = shutil.which(cand)
        if p:
            return p
    raise RuntimeError('Cross tool %s not found. Install gcc-arm-linux-gnueabihf (sudo apt-get install gcc-arm-linux-gnueabihf).' % name)


def build_ckit_js(c_path, sys_s_path, ld_path, cross_gcc=None):
    gcc = find_tool('arm-linux-gnueabihf-gcc', cross_gcc)
    ld = find_tool('arm-linux-gnueabihf-ld')
    with tempfile.TemporaryDirectory(prefix='l05g_ckit_') as td:
        o_c = os.path.join(td, 'ckit.o')
        o_s = os.path.join(td, 'sys.o')
        elf_p = os.path.join(td, 'ckit.elf')
        flags = ['-c', '-O2', '-march=armv6', '-mfloat-abi=soft', '-marm',
                 '-fno-pic', '-fno-pie', '-ffreestanding', '-fno-stack-protector', '-fno-builtin',
                 '-fno-unwind-tables', '-fno-asynchronous-unwind-tables']
        subprocess.check_call([gcc] + flags + ['-o', o_c, c_path], stderr=subprocess.PIPE)
        s_flags = ['-c', '-O2', '-march=armv6', '-mfloat-abi=soft', '-marm']
        subprocess.check_call([gcc] + s_flags + ['-o', o_s, sys_s_path], stderr=subprocess.PIPE)
        subprocess.check_call([ld, '-nostdlib', '--emit-relocs', '-T', ld_path, '-o', elf_p, o_c, o_s],
                              stderr=subprocess.PIPE)
        elf = open(elf_p, 'rb').read()

    e_shoff = struct.unpack('<I', elf[32:36])[0]
    e_shnum = struct.unpack('<H', elf[48:50])[0]
    e_shstrndx = struct.unpack('<H', elf[50:52])[0]
    secs = [struct.unpack('<IIIIIIIIII', elf[e_shoff + i * 40: e_shoff + (i + 1) * 40]) for i in range(e_shnum)]
    shstr_off = secs[e_shstrndx][4]

    def sname(off):
        end = elf.index(b'\x00', shstr_off + off)
        return elf[shstr_off + off:end].decode()

    max_addr = 0
    img_secs = []
    for sh in secs:
        nm = sname(sh[0])
        tp = sh[1]
        if nm in ('.text', '.rodata', '.data', '.bss') or nm.startswith('.rodata'):
            img_secs.append((nm, tp, sh[3], sh[4], sh[5]))
            if sh[3] + sh[5] > max_addr:
                max_addr = sh[3] + sh[5]
    img_size = (max_addr + 7) & ~7
    img = bytearray(img_size)
    for nm, tp, va, off, sz in img_secs:
        if tp == 1:
            img[va:va + sz] = elf[off:off + sz]

    symtab_sec = next(sh for sh in secs if sh[1] == 2)
    str_off = secs[symtab_sec[6]][4]
    syms = []
    for p in range(symtab_sec[4], symtab_sec[4] + symtab_sec[5], symtab_sec[9]):
        st_name, st_value, st_size, st_info, st_other, st_shndx = struct.unpack('<IIIBBH', elf[p:p + 16])
        syms.append((st_name, st_value, st_shndx, st_info))

    relocs = []
    for sh in secs:
        if sh[1] == 9:
            for p in range(sh[4], sh[4] + sh[5], sh[9]):
                r_offset, r_info = struct.unpack('<II', elf[p:p + 8])
                r_type = r_info & 0xff
                r_sym = r_info >> 8
                if r_type == 2:
                    a = struct.unpack('<I', img[r_offset:r_offset + 4])[0]
                    relocs.append([r_offset, a])
                elif r_type in (0, 28, 29, 30, 3):
                    pass
                else:
                    raise RuntimeError('Unsupported relocation type %d in ckit build' % r_type)

    exports = {}
    for st_name, st_value, st_shndx, st_info in syms:
        if st_name and st_shndx != 0 and (st_info & 0xf) in (0, 1, 2):
            stroff = str_off + st_name
            end = elf.index(b'\x00', stroff)
            nm = elf[stroff:end].decode()
            if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', nm):
                exports[nm] = st_value

    words = [struct.unpack('<I', bytes(img[i:i + 4]))[0] for i in range(0, len(img), 4)]
    woff = [i for i, w in enumerate(words) if w != 0]
    wval = [words[i] for i in woff]
    out_js = [
        f'var CKIT_WOFF = [{",".join(str(o) for o in woff)}];',
        f'var CKIT_WVAL = [{",".join(str(v) for v in wval)}];',
        f'var CKIT_SIZE = {img_size};',
        f'var CKIT_RELOC_OFF = [{",".join(str(r[0]) for r in relocs)}];',
        f'var CKIT_RELOC_VAL = [{",".join(str(r[1]) for r in relocs)}];',
        'function loadCKitRaw(base) {',
        '  for (var i = 0; i < CKIT_WOFF.length; i++) w32((base + CKIT_WOFF[i]*4) >>> 0, CKIT_WVAL[i] >>> 0);',
        '  for (var i = 0; i < CKIT_RELOC_OFF.length; i++) {',
        '    w32((base + CKIT_RELOC_OFF[i]) >>> 0, (base + CKIT_RELOC_VAL[i]) >>> 0);',
        '  }',
        '  return 0;',
        '}',
        'var CKIT_BASE = 0;',
        'function loadCKit(base) {',
        '  CKIT_BASE = base >>> 0;',
        '  loadCKitRaw(CKIT_BASE);',
        '  callArm(CKIT_BASE + CKIT_SYMS.ckit_zero_bss, 0, 0, 0, 0);',
        '  return CKIT_BASE;',
        '}',
        'function cCall(name, a0, a1, a2, a3, a4, a5) {',
        '  return callArm(CKIT_BASE + CKIT_SYMS[name], a0||0, a1||0, a2||0, a3||0, a4||0, a5||0);',
        '}',
    ]
    fn_items = ','.join(f'{k}:{v}' for k, v in sorted(exports.items()) if not k.startswith('__'))
    out_js.append(f'var CKIT_SYMS = {{{fn_items}}};')
    return '\n'.join(out_js) + '\n'
