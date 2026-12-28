#!/usr/bin/env python3
"""Builds the freestanding ARM helper.elf from csrc/helper.c into an out-of-tree dir.

All build artifacts (helper_payload.h, helper.elf) live under the caller's
state/build directory, never inside the repository.
"""
import os
import shutil
import struct
import subprocess


MARKER = b"echo 'IyEvYmluL3No"  # unique prefix of stage2 bootstrap line ("#!/bin/sh" base64)


def write_helper_header(build_dir, ts, w_arg):
    os.makedirs(build_dir, exist_ok=True)
    ts_s = str(ts)
    ds_base = '/data/chrome/tmp/.ds' + ts_s
    link_path = ds_base + '.txt.tmp'
    ds_txt_path = ds_base + '.txt'
    stage2_path = '/data/chrome/tmp/.s' + ts_s + '.sh'
    target = '/etc/dhcpcd/adjust_resolv_conf_priority'
    for s in (ds_base, link_path, ds_txt_path, stage2_path, target):
        assert '"' not in s and '\\' not in s and '\n' not in s, s
    assert MARKER in w_arg, 'w_arg must contain expected stage2 echo marker'
    warr = list(w_arg) + [0]
    marr = list(MARKER)
    h = (
        '#pragma once\n'
        '#define H_LINK_PATH "%s"\n' % link_path +
        '#define H_TARGET_PATH "%s"\n' % target +
        '#define H_DS_BASE "%s"\n' % ds_base +
        '#define H_DS_TXT "%s"\n' % ds_txt_path +
        '#define H_STAGE2_PATH "%s"\n' % stage2_path +
        '#define H_MARKER_LEN %d\n' % len(MARKER) +
        'static const unsigned char H_MARKER[%d] = {%s};\n' % (len(marr), ','.join(str(x) for x in marr)) +
        '#define H_WARG_LEN %d\n' % len(w_arg) +
        'static const unsigned char H_WARG[%d] = {%s};\n' % (len(warr), ','.join(str(x) for x in warr))
    )
    path = os.path.join(build_dir, 'helper_payload.h')
    with open(path, 'w') as f:
        f.write(h)
    return path


def find_cross_gcc(explicit=None):
    cands = []
    if explicit:
        cands.append(explicit)
    cands.extend(['arm-linux-gnueabihf-gcc', 'arm-linux-gnueabi-gcc'])
    for c in cands:
        p = shutil.which(c) if os.path.basename(c) == c else (c if os.path.isfile(c) and os.access(c, os.X_OK) else None)
        if p:
            return p
    raise RuntimeError(
        'No ARM cross-compiler found (tried arm-linux-gnueabihf-gcc, arm-linux-gnueabi-gcc). '
        'Install it with: sudo apt-get install gcc-arm-linux-gnueabihf '
        'or pass --cross-gcc <path> or use --helper-path <prebuilt_helper.elf>.')


def compile_helper(csrc_dir, state_dir, ts, w_arg, cross_gcc=None, helper_path=None):
    """Returns (elf_bytes, helper_path_on_disk, status_str)."""
    if helper_path:
        elf = open(helper_path, 'rb').read()
        assert elf[:4] == b'\x7fELF', '--helper-path file is not an ELF'
        return elf, helper_path, 'prebuilt (--helper-path)'

    gcc = find_cross_gcc(cross_gcc)
    build_dir = os.path.join(str(state_dir), 'build')
    write_helper_header(build_dir, ts, w_arg)
    out_elf = os.path.join(build_dir, 'helper.elf')
    c_src = os.path.join(str(csrc_dir), 'helper.c')
    ld_script = os.path.join(str(csrc_dir), 'helper.ld')
    cmd = [
        gcc, '-marm', '-O2', '-nostdlib', '-static', '-no-pie', '-fno-pic',
        '-fno-stack-protector', '-fno-builtin', '-fno-unwind-tables', '-fno-asynchronous-unwind-tables',
        '-I' + str(build_dir), '-Wl,--script=' + ld_script, '-Wl,-z,noseparate-code', '-Wl,--build-id=none',
        '-o', out_elf, c_src,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError('helper.c cross-compile failed (rc=%d):\n%s' % (r.returncode, r.stderr[:1500]))
    elf = open(out_elf, 'rb').read()
    assert elf[:4] == b'\x7fELF', 'compiled helper is not an ELF'
    return elf, out_elf, 'compiled from csrc/helper.c with ' + gcc


def test_helper_unicorn(elf, expect_warg):
    """Emulates helper ELF syscalls in Unicorn across 3 branches and asserts sequence.

    Returns 'passed' when run, or 'skipped' if python 'unicorn' is not installed.
    """
    try:
        from unicorn import Uc, UC_ARCH_ARM, UC_MODE_ARM, UC_HOOK_INTR, UC_PROT_ALL
        from unicorn.arm_const import UC_ARM_REG_SP, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R7
    except ImportError:
        return 'skipped'

    e_phoff = struct.unpack_from('<I', elf, 28)[0]
    e_phentsize = struct.unpack_from('<H', elf, 42)[0]
    e_phnum = struct.unpack_from('<H', elf, 44)[0]
    e_entry = struct.unpack_from('<I', elf, 24)[0]
    segs = []
    for i in range(e_phnum):
        off = e_phoff + i * e_phentsize
        p_type, p_offset, p_vaddr, _p_paddr, p_filesz, p_memsz, _p_flags, _p_align = struct.unpack_from('<8I', elf, off)
        if p_type == 1:
            segs.append((p_offset, p_vaddr, p_filesz, p_memsz))

    def read_cstr(uc, a):
        out = b''
        for _ in range(16384):
            c = bytes(uc.mem_read(a, 1))
            if c == b'\x00':
                break
            out += c
            a += 1
        return out.decode('latin1')

    results = {}
    for mode_name, fork_ret in (('child', 0), ('parent_ok', 1234), ('parent_notfound_exit', 1234),
                                ('parent_netmgr_retry', 1234)):
        mu = Uc(UC_ARCH_ARM, UC_MODE_ARM)
        mapped_pages = set()
        for p_offset, p_vaddr, p_filesz, p_memsz in segs:
            va_lo = p_vaddr & ~0xfff
            va_hi = (p_vaddr + max(p_memsz, 1) + 0xfff) & ~0xfff
            for pg in range(va_lo, va_hi, 0x1000):
                if pg not in mapped_pages:
                    mu.mem_map(pg, 0x1000, UC_PROT_ALL)
                    mapped_pages.add(pg)
            mu.mem_write(p_vaddr, elf[p_offset:p_offset + p_filesz])
        STACK_TOP = 0x70010000
        mu.mem_map(0x70000000, 0x20000, UC_PROT_ALL)
        mu.reg_write(UC_ARM_REG_SP, STACK_TOP - 0x100)
        fake_file = b'NOTE: dumpstate\n== Why: \n' + expect_warg + b'\nrest of dumpstate...\n'

        calls = []
        state = {'s2_polls': 0, 'reaped': False}

        def hook_intr(uc, intno, user_data):
            r7 = uc.reg_read(UC_ARM_REG_R7)
            if r7 == 10:
                calls.append(('unlink', read_cstr(uc, uc.reg_read(UC_ARM_REG_R0))))
                uc.reg_write(UC_ARM_REG_R0, 0)
            elif r7 == 83:
                calls.append(('symlink', read_cstr(uc, uc.reg_read(UC_ARM_REG_R0)), read_cstr(uc, uc.reg_read(UC_ARM_REG_R1))))
                uc.reg_write(UC_ARM_REG_R0, 0)
            elif r7 == 2:
                calls.append(('fork',))
                uc.reg_write(UC_ARM_REG_R0, fork_ret)
            elif r7 == 11:
                path = read_cstr(uc, uc.reg_read(UC_ARM_REG_R0))
                argv_ptr = uc.reg_read(UC_ARM_REG_R1)
                argv = []
                for k in range(8):
                    p = struct.unpack('<I', bytes(uc.mem_read(argv_ptr + 4 * k, 4)))[0]
                    if p == 0:
                        break
                    argv.append(read_cstr(uc, p))
                calls.append(('execve', path, argv))
                uc.emu_stop()
            elif r7 == 162:
                ts_sec, ts_ns = struct.unpack('<2i', bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R0), 8)))
                calls.append(('nanosleep', ts_sec, ts_ns))
                uc.reg_write(UC_ARM_REG_R0, 0)
            elif r7 == 114:  # wait4(pid, status, options, rusage)
                wpid = uc.reg_read(UC_ARM_REG_R0)
                opts = uc.reg_read(UC_ARM_REG_R2)
                r3 = uc.reg_read(UC_ARM_REG_R3)
                calls.append(('wait4', wpid, opts, r3))
                if mode_name in ('parent_notfound_exit',):
                    uc.reg_write(UC_ARM_REG_R0, 0)  # child still running, no marker
                else:
                    state['reaped'] = True
                    uc.reg_write(UC_ARM_REG_R0, wpid)  # reaped child pid
            elif r7 == 33:  # access(path, mode)
                pth = read_cstr(uc, uc.reg_read(UC_ARM_REG_R0))
                state['s2_polls'] += 1
                calls.append(('access', pth))
                if mode_name == 'parent_netmgr_retry' and state['s2_polls'] < 30:
                    # First net_mgr poke gets no stage2 script at all (times out after 24 polls).
                    uc.reg_write(UC_ARM_REG_R0, 0xffffffff)  # -ENOENT
                else:
                    # Script exists on first poll of a successful window, then disappears.
                    # Alternate present/absent across consecutive polls:
                    cyc = state['s2_polls'] % 3
                    uc.reg_write(UC_ARM_REG_R0, 0 if cyc == 1 else 0xffffffff)
            elif r7 == 5:
                calls.append(('open', read_cstr(uc, uc.reg_read(UC_ARM_REG_R0))))
                uc.reg_write(UC_ARM_REG_R0, 42)
            elif r7 == 3:
                buf = uc.reg_read(UC_ARM_REG_R1)
                cnt = uc.reg_read(UC_ARM_REG_R2)
                if mode_name == 'parent_notfound_exit':
                    data_b = b'original script without marker'[:min(cnt, 33)]
                else:
                    data_b = fake_file[:cnt]
                uc.mem_write(buf, data_b)
                calls.append(('read', len(data_b)))
                uc.reg_write(UC_ARM_REG_R0, len(data_b))
            elif r7 == 6:
                calls.append(('close', uc.reg_read(UC_ARM_REG_R0)))
                uc.reg_write(UC_ARM_REG_R0, 0)
            elif r7 == 281:
                calls.append(('socket', uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1), uc.reg_read(UC_ARM_REG_R2)))
                uc.reg_write(UC_ARM_REG_R0, 43)
            elif r7 == 283:
                fd = uc.reg_read(UC_ARM_REG_R0)
                addr_ptr = uc.reg_read(UC_ARM_REG_R1)
                alen = uc.reg_read(UC_ARM_REG_R2)
                raw = bytes(uc.mem_read(addr_ptr, min(alen, 64)))
                fam = struct.unpack('<H', raw[:2])[0]
                path = raw[2:].split(b'\x00')[0]
                calls.append(('connect', fd, fam, path, alen))
                uc.reg_write(UC_ARM_REG_R0, 0)
            elif r7 == 4:
                fd = uc.reg_read(UC_ARM_REG_R0)
                bptr = uc.reg_read(UC_ARM_REG_R1)
                cnt = uc.reg_read(UC_ARM_REG_R2)
                data_b = bytes(uc.mem_read(bptr, cnt))
                calls.append(('write', fd, data_b))
                uc.reg_write(UC_ARM_REG_R0, cnt)
            elif r7 == 1:
                calls.append(('exit', uc.reg_read(UC_ARM_REG_R0)))
                uc.emu_stop()
            else:
                raise RuntimeError('unexpected syscall %d' % r7)

        mu.hook_add(UC_HOOK_INTR, hook_intr)
        try:
            mu.emu_start(e_entry, STACK_TOP, timeout=60 * 1000000)
        except Exception as ex:
            raise RuntimeError('unicorn fail %s: %s calls=%s' % (mode_name, ex, [(c[0], len(str(c))) for c in calls]))
        results[mode_name] = calls

    assert any(c[0] == 'execve' and c[1] == '/chrome/dumpstate' and len(c[2]) == 5 and
               c[2][4].encode('latin1') == expect_warg for c in results['child']), 'child execve mismatch'
    pcalls = results['parent_ok']
    assert any(c[0] == 'symlink' for c in pcalls)
    assert any(c[0] == 'wait4' and c[1] == 1234 and c[3] == 0 for c in pcalls), 'wait4 must pass NULL rusage (r3=0)'
    assert any(c[0] == 'connect' and c[3] == b'/dev/socket/net_mgr' for c in pcalls)
    assert any(c[0] == 'write' and c[2] == b'dns google_server 1\x00' for c in pcalls)
    assert pcalls[-1] == ('exit', 0), pcalls[-1]
    nf = results['parent_notfound_exit']
    assert not any(c[0] == 'write' for c in nf)
    assert nf[-1] == ('exit', 11), nf[-1]
    rc = results['parent_netmgr_retry']
    assert rc[-1] == ('exit', 0), rc[-1]
    writes = [c for c in rc if c[0] == 'write' and c[2] == b'dns google_server 1\x00']
    assert len(writes) >= 2, 'expected retry poke to net_mgr in parent_netmgr_retry, got %d' % len(writes)
    return 'passed'
