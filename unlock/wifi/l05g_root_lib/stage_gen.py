#!/usr/bin/env python3
"""Offline stage2 / bootstrap (-w) payload generator for the L05G net_mgr root chain.

Writes ONLY 0600 private state files under stage_dir (outside any git repository).
Never prints keys or payload contents, and never bundles vendor scripts.

On-target guarantees:
  - Dropbear runs key-only: '-s' disables password logins; no blank-password flags are used.
  - 'unset ANDROID_PROPERTY_WORKSPACE' bypasses the release-track ('stable-channel')
    sshd gate for that one process without modifying /system/build.prop.
  - Per-device dropbear host key is generated ON the speaker via
    /system/usr/bin/sshd_keys -t ecdsa -f <file> -s 256 (never shared in git).
  - /etc/dhcpcd/adjust_resolv_conf_priority is restored byte-for-byte from the
    device's own read-only squashfs copy (/system.ro/etc/dhcpcd/adjust_resolv_conf_priority)
    with mode 0700 and owner 1013:1013.

Only device commands verified present on stock L05G are used: sh, ls, cat, rm, grep,
echo, base64, chmod, chown, mkdir, sleep, cp, flock, sshd_keys (no '[' or 'test').
"""
import base64
import json
import os
import time

STOCK_TARGET = '/etc/dhcpcd/adjust_resolv_conf_priority'
SYSTEM_RO_TARGET = '/system.ro/etc/dhcpcd/adjust_resolv_conf_priority'
IM_PATH = '/system/usr/bin/insert_modules.sh'


def write0600(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
    finally:
        os.close(fd)
    return path


def start_ssh_script(ssh_port=2222):
    return (
        '#!/bin/sh\n'
        '# Key-only Dropbear launcher (bypass release-track gate via env unset).\n'
        'unset ANDROID_PROPERTY_WORKSPACE\n'
        '# Close inherited fds 3..9 so Dropbear never keeps an outer flock lock open.\n'
        'for _fd in 3 4 5 6 7 8 9; do eval "exec ${_fd}>&-" 2>/dev/null || true; eval "exec ${_fd}<&-" 2>/dev/null || true; done\n'
        'mkdir -p /.ssh /etc/dropbear\n'
        'chmod 700 /.ssh\n'
        'cp /data/ssh/authorized_keys /.ssh/authorized_keys\n'
        'chmod 600 /.ssh/authorized_keys\n'
        'exec /system/usr/bin/sshd -R -r /data/ssh/dropbear_ecdsa_host_key -s -p '
        + str(int(ssh_port)) + ' -E >> /data/ssh/dropbear.log 2>&1\n'
    ).encode('ascii')


def make_stage(stage_dir, last_ts_path=None, ssh_port=2222, pub_key_filename='id_ecdsa.pub'):
    os.makedirs(stage_dir, exist_ok=True)
    os.chmod(stage_dir, 0o700)

    now = int(time.time())
    last_ts = 0
    if last_ts_path and os.path.exists(last_ts_path):
        try:
            last_ts = int(open(last_ts_path).read().strip() or '0')
        except Exception:
            last_ts = 0
    ts = max(now, last_ts + 1)
    if last_ts_path:
        write0600(last_ts_path, str(ts).encode('ascii'))

    pub_path = os.path.join(stage_dir, pub_key_filename)
    auth_keys = open(pub_path, 'rb').read().strip() + b'\n'
    assert b'ecdsa-sha2-nistp256' in auth_keys, 'authorized_keys must be ECDSA nistp256'
    start_ssh = start_ssh_script(ssh_port)

    ts_str = str(ts)
    ds_base = '/data/chrome/tmp/.ds' + ts_str
    ds_tmp_symlink = ds_base + '.txt.tmp'
    target_script = STOCK_TARGET
    stage2_remote = '/data/chrome/tmp/.s' + ts_str + '.sh'
    hook_line = 'sh /data/ssh/start_ssh.sh >> /data/ssh/dropbear.log 2>&1 &'

    b64 = lambda b: base64.b64encode(b).decode('ascii')

    stage2_lines = [
        '#!/bin/sh',
        'umask 077',
        'DSSH=/data/ssh',
        'TS=' + ts_str,
        'LOG=/data/ssh/install-' + ts_str + '.log',
        'mkdir -p "$DSSH"',
        'chmod 0700 "$DSSH"',
        'exec >>"$LOG" 2>&1',
        'echo "stage2 start $(date)"',
        # 1) Generate per-device dropbear host key ON the speaker if not already present.
        'if ls "$DSSH/dropbear_ecdsa_host_key" >/dev/null 2>&1; then :; else /system/usr/bin/sshd_keys -t ecdsa -f "$DSSH/dropbear_ecdsa_host_key" -s 256; fi',
        'chmod 0600 "$DSSH/dropbear_ecdsa_host_key"',
        'chown 0:0 "$DSSH/dropbear_ecdsa_host_key"',
        # 2) Install client authorized_keys and key-only start script.
        'echo \'' + b64(auth_keys) + '\' | /bin/base64 -d > "$DSSH/authorized_keys"',
        'chmod 0600 "$DSSH/authorized_keys"',
        'chown 0:0 "$DSSH/authorized_keys"',
        'echo \'' + b64(start_ssh) + '\' | /bin/base64 -d > "$DSSH/start_ssh.sh"',
        'chmod 0755 "$DSSH/start_ssh.sh"',
        'chown 0:0 "$DSSH/start_ssh.sh"',
        'mkdir -p /etc/dropbear /.ssh',
        'chmod 0700 /.ssh',
        'cp "$DSSH/authorized_keys" /.ssh/authorized_keys',
        'chmod 0600 /.ssh/authorized_keys',
        'chown 0:0 /.ssh/authorized_keys /.ssh',
        # 3) Restore stock dhcpcd trigger script ON the speaker from read-only squashfs (/system.ro)
        #    in place (preserves inode), with exact stock mode/owner, then run once with arg "true".
        'cat ' + SYSTEM_RO_TARGET + ' > ' + target_script,
        'chmod 0700 ' + target_script,
        'chown 1013:1013 ' + target_script,
        'sh ' + target_script + ' true >/dev/null 2>&1 || true',
        # Remove leftover symlinks from dumpstate (.txt.tmp renamed to .txt); rm on symlink never touches target.
        'rm -f ' + ds_tmp_symlink + ' ' + (ds_base + '.txt'),
        # 4) Save pre-hook insert_modules.sh reference copy and add our single hook (idempotently).
        'if ls "$DSSH/insert_modules.sh.orig" >/dev/null 2>&1; then :; else cat ' + IM_PATH + ' > "$DSSH/insert_modules.sh.orig"; fi',
        'if ! grep -q "/data/ssh/start_ssh.sh" "' + IM_PATH + '"; then echo "' + hook_line + '" >> "' + IM_PATH + '"; fi',
        'chmod 0755 "' + IM_PATH + '"',
        'chown 0:0 "' + IM_PATH + '"',
        # 5) Stop any stale sshd instances on our port (runs as root from net_mgr, not an SSH
        #    session, so killing them never drops our own channel), then start fresh dropbear.
        #    Only comm (builtin read) and cat on cmdline — no external tr, works in BusyBox ash & dash.
        "STALE=\"\"",
        "for p in /proc/[0-9]*; do cm=\"\"; IFS= read -r cm < \"$p/comm\" 2>/dev/null || continue; case \"$cm\" in *sshd*|*dropbear*) ;; *) continue;; esac; c=$(cat \"$p/cmdline\" 2>/dev/null) || continue; case \"$c\" in *\"-p" + str(int(ssh_port)) + "\"*[!0-9]*|*\"-p" + str(int(ssh_port)) + "\") STALE=\"$STALE ${p##*/}\";; esac; done",
        'for n in $STALE; do kill "$n" 2>/dev/null || true; done',
        'sleep 1',
        'for n in $STALE; do kill -9 "$n" 2>/dev/null || true; done',
        'sh "$DSSH/start_ssh.sh" >> "$DSSH/dropbear.log" 2>&1',
        'sleep 1',
        'echo ' + ts_str + ' > "$DSSH/.install_done"',
        'chmod 0644 "$DSSH/.install_done"',
        'rm -f ' + stage2_remote,
        'echo "stage2 done"',
    ]
    stage2 = ('\n'.join(stage2_lines) + '\n').encode('ascii')

    bootstrap_line = "echo '" + b64(stage2) + "' | /bin/base64 -d > " + stage2_remote + " && exec /bin/sh " + stage2_remote
    w_arg = ('\n' + bootstrap_line + '\nexit 0\n').encode('ascii')
    assert b'\x00' not in w_arg

    write0600(os.path.join(stage_dir, 'start_ssh.sh'), start_ssh)
    write0600(os.path.join(stage_dir, 'stage2.sh'), stage2)
    write0600(os.path.join(stage_dir, 'w_arg.bin'), w_arg)
    write0600(os.path.join(stage_dir, 'bootstrap_line.txt'), bootstrap_line.encode('ascii'))

    meta = {
        'ts': ts_str,
        'symlink_linkpath': ds_tmp_symlink,
        'symlink_target': target_script,
        'ds_base': ds_base,
        'ssh_port': int(ssh_port),
        'w_arg_file': os.path.join(stage_dir, 'w_arg.bin'),
    }
    write0600(os.path.join(stage_dir, 'chain_plan.json'), json.dumps(meta, indent=2).encode('utf-8'))
    return ts_str, meta, w_arg
