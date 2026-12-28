#!/bin/sh
# Harden SSH (Dropbear 2016.74) on a rooted Xiaomi L05G speaker to key-only auth.
#
# POSIX /bin/sh (BusyBox ash compatible; no bashisms, no arrays).
# Runs ON the speaker as root by default, or against a staging directory when
# ROOT is set (ROOT=/tmp/testroot is used by the unit tests).
#
# What it does:
#   * Validates every public key line: allows ecdsa-sha2-nistp256 (recommended)
#     and ssh-rsa (with SHA-1 warning); rejects ssh-ed25519 / sk-* keys.
#   * Backs up start_ssh.sh, restart_secure.sh (if present), authorized_keys
#     (if present), and /usr/bin/insert_modules.sh into
#     /data/ssh/backup-<timestamp>/ before changing anything.
#   * Writes key-only Dropbear startup script (-s, never blank-password mode)
#     using /.ssh/authorized_keys (because /etc/ld.so.preload libc_stubs.so
#     overrides getpwnam("root") to pw_dir="/"). Unsets ANDROID_PROPERTY_WORKSPACE
#     for sshd so the stock stable-channel release-track gate does not kill sshd
#     at startup on units whose property workspace still says stable-channel.
#   * Updates /usr/bin/insert_modules.sh IN PLACE (temp file + cat > target)
#     so overlayfs upperdir (/cache/.system.overlay) is updated without
#     replacing inodes, symlinks, or bind mounts. Never touches workdir.
#   * Never modifies /etc/passwd. Never runs saveenv or writes partitions.

set -u

info() {
    printf '%s\n' "$*"
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'USAGE'
Usage: sh harden_ssh.sh [options]

Options:
  --pubkey-file FILE   Path to public keys file (default: existing /data/ssh/authorized_keys)
  --port PORT          SSH port to listen on (default: 2222)
  --dry-run            Show plan and generated script without changing any files
  --revert DIR         Restore files from backup directory DIR (created by this script)
  --restart            After applying, restart sshd detached (current SSH sessions drop!)
  -h, --help           Show this help

Environment:
  ROOT                 Prefix for filesystem paths (default: "" = real root on speaker)
USAGE
}

PORT="2222"
PUBKEY_FILE=""
DRY_RUN="0"
REVERT_DIR=""
DO_RESTART="0"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --pubkey-file)
            [ "$#" -ge 2 ] || die "--pubkey-file requires a file path"
            PUBKEY_FILE="$2"
            shift 2
            ;;
        --port)
            [ "$#" -ge 2 ] || die "--port requires a number"
            PORT="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN="1"
            shift
            ;;
        --revert)
            [ "$#" -ge 2 ] || die "--revert requires a backup directory"
            REVERT_DIR="$2"
            shift 2
            ;;
        --restart)
            DO_RESTART="1"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown argument: $1 (use --help)"
            ;;
    esac
done

ROOT="${ROOT:-}"
if [ -n "$ROOT" ]; then
    [ -d "$ROOT" ] || die "ROOT directory does not exist: $ROOT"
    ROOT=$(cd "$ROOT" && pwd) || die "Cannot resolve ROOT directory"
fi

# Validate port without octal surprises from leading zeros.
case "$PORT" in
    0) die "Port must be 1..65535" ;;
    [1-9]|[1-9][0-9]|[1-9][0-9][0-9]|[1-9][0-9][0-9][0-9]|[1-5][0-9][0-9][0-9][0-9]|6[0-4][0-9][0-9][0-9]|65[0-4][0-9][0-9]|655[0-2][0-9]|6553[0-5]) ;;
    *) die "Invalid --port value '$PORT' (expected integer 1..65535, no leading zeros)" ;;
esac

SSH_DIR="${ROOT}/data/ssh"
AUTH_KEYS="${SSH_DIR}/authorized_keys"
HOST_KEY="${SSH_DIR}/dropbear_ecdsa_host_key"
START_SCRIPT="${SSH_DIR}/start_ssh.sh"
RESTART_SCRIPT="${SSH_DIR}/restart_secure.sh"
INSERT_MODULES="${ROOT}/usr/bin/insert_modules.sh"

TMP_KEYS=""
TMP_WORK=""
cleanup() {
    if [ -n "$TMP_KEYS" ]; then
        rm -f "$TMP_KEYS"
    fi
    if [ -n "$TMP_WORK" ]; then
        rm -f "$TMP_WORK"
    fi
}
trap cleanup EXIT HUP INT TERM

TMP_BASE="${TMPDIR:-/tmp}"
TMP_KEYS="${TMP_BASE}/.harden_ssh_keys.$$"
TMP_WORK="${TMP_BASE}/.harden_ssh_tmp.$$"

validate_keys_file() {
    vfile="$1"
    [ -f "$vfile" ] || die "Public key file not found: $vfile (generate one with: ssh-keygen -t ecdsa -f ~/.ssh/l05g_ecdsa)"

    : > "$TMP_KEYS" || die "Cannot write temporary key list in $TMP_BASE"
    vcount=0
    vline=0
    while IFS= read -r rawline || [ -n "$rawline" ]; do
        vline=$((vline + 1))
        # Strip CR (Windows line endings) and leading/trailing whitespace.
        clean=$(printf '%s' "$rawline" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
        case "$clean" in
            ''|\#*) continue ;;
        esac
        # Intentional word splitting of one authorized_keys line into fields
        # inside function-local positional parameters (no globbing via set -f).
        set -f
        # shellcheck disable=SC2086
        set -- $clean
        set +f
        ktype="${1:-}"
        kb64="${2:-}"
        case "$ktype" in
            ecdsa-sha2-nistp256)
                info "Key line $vline: accepted ecdsa-sha2-nistp256 (recommended)"
                ;;
            ssh-rsa)
                info "Key line $vline: WARNING accepting ssh-rsa. Dropbear 2016.74 uses SHA-1 for RSA; modern OpenSSH (>=8.8) clients need '-o PubkeyAcceptedAlgorithms=+ssh-rsa'. Prefer ECDSA (ssh-keygen -t ecdsa)."
                ;;
            ssh-ed25519|ssh-ed25519-cert-v01@openssh.com)
                die "Rejected Ed25519 key on line $vline: stock Dropbear 2016.74 has NO Ed25519 support ('Pubkey auth attempt with unknown algo'). Generate an ECDSA key instead: ssh-keygen -t ecdsa -f ~/.ssh/l05g_ecdsa"
                ;;
            sk-*)
                die "Rejected security-key/FIDO key type '$ktype' on line $vline: unsupported by Dropbear 2016.74. Use 'ssh-keygen -t ecdsa'."
                ;;
            *)
                die "Unsupported or unexpected key token '$ktype' on line $vline. Lines must start directly with 'ecdsa-sha2-nistp256' or 'ssh-rsa' (authorized_keys options prefixes such as command=\"...\" are intentionally rejected so validation stays unambiguous). Generate: ssh-keygen -t ecdsa"
                ;;
        esac
        case "$kb64" in
            ''|*[!A-Za-z0-9+/=]*)
                die "Malformed base64 key data on line $vline in $vfile"
                ;;
        esac
        printf '%s\n' "$clean" >> "$TMP_KEYS" || die "Failed writing validated keys"
        vcount=$((vcount + 1))
    done < "$vfile"

    [ "$vcount" -gt 0 ] || die "No public keys found in $vfile (pass --pubkey-file with your .pub file)"
    info "Validated $vcount public key(s) from $vfile"
}

write_start_script() {
    # NOTE: deliberately no '-B' anywhere (also not in comments) and no '-w'.
    # Uses literal on-speaker paths because this file executes at boot on speaker.
    cat > "$TMP_WORK" <<EOF
#!/bin/sh
# Managed by hermes-l05g harden_ssh.sh: key-only Dropbear (flag -s disables blank passwords).
mkdir -p /etc/dropbear
mkdir -p /.ssh
chmod 700 /.ssh
cp /data/ssh/authorized_keys /.ssh/authorized_keys
chmod 600 /.ssh/authorized_keys
# Stock Dropbear exits with "disabled on stable-channel" when ro.product.release.track
# is stable-channel in the Android property workspace (checked once at startup via
# property_get, which libglibc_bridge reads from ANDROID_PROPERTY_WORKSPACE).
# Unset only for this sshd process (verified in QEMU on stock dropbearmulti).
unset ANDROID_PROPERTY_WORKSPACE
/system/usr/bin/sshd -R -r /data/ssh/dropbear_ecdsa_host_key -s -p ${PORT} -E >> /data/ssh/dropbear.log 2>&1
EOF
}

write_restart_script() {
    cat > "$TMP_WORK" <<EOF
#!/bin/sh
# Detached helper for restarting Dropbear safely after an SSH command returns.
sleep 1
killall sshd 2>/dev/null
sleep 1
sh ${START_SCRIPT} &
EOF
}

replace_in_place() {
    # Write temp content (already in $TMP_WORK) to target without replacing
    # target inode/symlink (important for overlayfs and bind-mounted files).
    target="$1"
    mode="$2"
    cat "$TMP_WORK" > "$target" || die "Failed writing $target"
    chmod "$mode" "$target" || die "Failed setting mode $mode on $target"
}

ensure_hook_text() {
    # Appends hook only when start_ssh.sh is not already referenced.
    im_target="$1"
    if grep -F '/data/ssh/start_ssh.sh' "$im_target" >/dev/null 2>&1; then
        info "Startup hook already references /data/ssh/start_ssh.sh in $im_target (idempotent: no duplicate added)."
        return 1
    fi
    {
        printf '\n# hermes-l05g SSH start hook\n'
        printf 'sh /data/ssh/start_ssh.sh &\n'
    } >> "$TMP_WORK"
    return 0
}

do_revert() {
    rdir="$1"
    if [ ! -d "$rdir" ] && [ -n "$ROOT" ] && [ -d "${ROOT}${rdir}" ]; then
        rdir="${ROOT}${rdir}"
    fi
    [ -d "$rdir" ] || die "Backup directory not found: $rdir"

    info "Reverting from backup directory: $rdir"
    for pair in \
        "start_ssh.sh:$START_SCRIPT:0755" \
        "restart_secure.sh:$RESTART_SCRIPT:0755" \
        "insert_modules.sh:$INSERT_MODULES:0755" \
        "authorized_keys:$AUTH_KEYS:0600"; do
        bname=${pair%%:*}
        rest=${pair#*:}
        tpath=${rest%:*}
        tmode=${rest##*:}
        if [ -f "$rdir/$bname" ]; then
            if [ "$DRY_RUN" = "1" ]; then
                info "[dry-run] Would restore $bname -> $tpath"
            else
                info "Restoring $tpath"
                cat "$rdir/$bname" > "$TMP_WORK"
                replace_in_place "$tpath" "$tmode"
            fi
        fi
    done
    if [ -f "$rdir/missing.txt" ]; then
        while IFS= read -r mname || [ -n "$mname" ]; do
            case "$mname" in
                start_ssh.sh) tpath="$START_SCRIPT" ;;
                restart_secure.sh) tpath="$RESTART_SCRIPT" ;;
                insert_modules.sh) tpath="$INSERT_MODULES" ;;
                authorized_keys) tpath="$AUTH_KEYS" ;;
                *) continue ;;
            esac
            if [ "$DRY_RUN" = "1" ]; then
                info "[dry-run] Would remove $tpath (did not exist before harden_ssh.sh)"
            else
                info "Removing $tpath (created after backup)"
                rm -f "$tpath"
            fi
        done < "$rdir/missing.txt"
    fi
    if [ "$DRY_RUN" = "1" ]; then
        info "[dry-run] Revert preview complete. Nothing was changed."
    else
        info "Revert complete. Note: a currently running sshd keeps its old flags until restarted or until next boot."
    fi
    exit 0
}

if [ -n "$REVERT_DIR" ]; then
    do_revert "$REVERT_DIR"
fi

if [ "$ROOT" = "" ] && [ "$(id -u)" -ne 0 ]; then
    die "Run as root on the speaker (or set ROOT=/some/staging/dir for testing)"
fi

[ -f "$INSERT_MODULES" ] || die "Startup script not found: $INSERT_MODULES (check that /system overlay is mounted and edit the overlay path)"

SRC_KEYS="$PUBKEY_FILE"
if [ -z "$SRC_KEYS" ]; then
    SRC_KEYS="$AUTH_KEYS"
    [ -f "$SRC_KEYS" ] || die "No --pubkey-file given and no existing $AUTH_KEYS found. Copy your ECDSA public key first or pass --pubkey-file FILE."
fi

validate_keys_file "$SRC_KEYS"

RESOLVED_IM="$INSERT_MODULES"
if command -v readlink >/dev/null 2>&1; then
    RLINK=$(readlink -f "$INSERT_MODULES" 2>/dev/null || true)
    if [ -n "$RLINK" ]; then
        RESOLVED_IM="$RLINK"
    fi
fi
if [ "$ROOT" = "" ]; then
    case "$RESOLVED_IM" in
        */system/usr/*) ;;
        *)
            info "NOTE: $INSERT_MODULES resolves to $RESOLVED_IM. Verify it is on the persistent /system overlay (check 'cat /proc/mounts' and 'readlink -f $INSERT_MODULES'); editing rootfs ramfs files will NOT persist across reboot."
            ;;
    esac
fi

im_has_hook="0"
if grep -F '/data/ssh/start_ssh.sh' "$INSERT_MODULES" >/dev/null 2>&1; then
    im_has_hook="1"
fi

if [ "$DRY_RUN" = "1" ]; then
    info "[dry-run] Public keys OK -> would write $AUTH_KEYS (mode 0600)"
    info "[dry-run] Would write $START_SCRIPT (mode 0755) with content:"
    write_start_script
    sed 's/^/[dry-run]   | /' "$TMP_WORK"
    rm -f "$TMP_WORK"
    if [ "$im_has_hook" = "1" ]; then
        info "[dry-run] $INSERT_MODULES already has start_ssh.sh hook: no change needed"
    else
        info "[dry-run] Would append 'sh /data/ssh/start_ssh.sh &' to $INSERT_MODULES (in place)"
    fi
    info "[dry-run] Would back up originals into $SSH_DIR/backup-<timestamp>/"
    if [ "$DO_RESTART" = "1" ]; then
        info "[dry-run] Would restart sshd detached after 1s (would drop existing SSH sessions)"
    else
        info "[dry-run] Restart NOT requested (--restart not given)"
    fi
    info "[dry-run] Complete. Nothing was changed on disk."
    exit 0
fi

# Fail fast BEFORE any filesystem mutation if a needed host key cannot be created.
if [ ! -s "$HOST_KEY" ] && [ ! -x "${ROOT}/system/usr/bin/sshd_keys" ]; then
    die "No host key at $HOST_KEY and ${ROOT}/system/usr/bin/sshd_keys not found. Generate one on PC with 'dropbearkey -t ecdsa -s 256 -f dropbear_ecdsa_host_key' (package dropbear-bin) and copy it to $HOST_KEY (mode 0600). Also create /etc/dropbear so -R never fails."
fi

# Create persistent SSH directory and ensure a host key exists.
mkdir -p "$SSH_DIR" || die "Cannot create $SSH_DIR"
chmod 0700 "$SSH_DIR" || die "Cannot set mode 0700 on $SSH_DIR"

if [ ! -s "$HOST_KEY" ]; then
    info "Host key $HOST_KEY missing; trying on-speaker key generator (/system/usr/bin/sshd_keys)..."
    if [ -x "${ROOT}/system/usr/bin/sshd_keys" ]; then
        if LD_LIBRARY_PATH="${ROOT}/system/lib:/system/lib:${ROOT}/lib:/lib" \
            "${ROOT}/system/usr/bin/sshd_keys" -t ecdsa -s 256 -f "$HOST_KEY"; then
            info "Generated ECDSA host key at $HOST_KEY"
        else
            die "sshd_keys failed to generate host key. Generate one on your PC with 'dropbearkey -t ecdsa -s 256 -f dropbear_ecdsa_host_key' (package dropbear-bin) and copy it to $HOST_KEY (mode 0600)."
        fi
    else
        die "No host key at $HOST_KEY and ${ROOT}/system/usr/bin/sshd_keys not found. Generate one on PC with 'dropbearkey -t ecdsa -s 256 -f dropbear_ecdsa_host_key' (package dropbear-bin) and copy it to $HOST_KEY (mode 0600). Also create /etc/dropbear so -R never fails."
    fi
fi
chmod 0600 "$HOST_KEY" || die "Cannot set mode 0600 on $HOST_KEY"

# Backups (in /data/ssh which is persistent UBIFS, not ramfs).
BK_BASE="${SSH_DIR}/backup-$(date +%Y%m%d-%H%M%S)"
BK_DIR="$BK_BASE"
suffix=1
while [ -e "$BK_DIR" ]; do
    BK_DIR="${BK_BASE}-${suffix}"
    suffix=$((suffix + 1))
done
mkdir -p "$BK_DIR" || die "Cannot create backup directory $BK_DIR"
chmod 0700 "$BK_DIR"

MISSING_FILE="$BK_DIR/missing.txt"
: > "$MISSING_FILE"

backup_one() {
    src="$1"
    bname="$2"
    if [ -f "$src" ]; then
        cat "$src" > "$BK_DIR/$bname" || die "Failed backing up $src"
        chmod 0600 "$BK_DIR/$bname"
    else
        printf '%s\n' "$bname" >> "$MISSING_FILE"
    fi
}
backup_one "$START_SCRIPT" "start_ssh.sh"
backup_one "$RESTART_SCRIPT" "restart_secure.sh"
backup_one "$INSERT_MODULES" "insert_modules.sh"
backup_one "$AUTH_KEYS" "authorized_keys"
info "Originals backed up to: $BK_DIR"

# Install persistent authorized_keys (0600).
cat "$TMP_KEYS" > "$TMP_WORK"
replace_in_place "$AUTH_KEYS" "0600"

# Populate /.ssh immediately for this boot too (rootfs is ramfs; start_ssh.sh
# recreates it from /data/ssh on every boot/restart).
mkdir -p "${ROOT}/.ssh" || die "Cannot create ${ROOT}/.ssh"
chmod 0700 "${ROOT}/.ssh"
if ! cp "$AUTH_KEYS" "${ROOT}/.ssh/authorized_keys"; then
    die "Failed copying authorized_keys to ${ROOT}/.ssh/authorized_keys"
fi
chmod 0600 "${ROOT}/.ssh/authorized_keys"
mkdir -p "${ROOT}/etc/dropbear"

# Write hardened start_ssh.sh and restart_secure.sh.
write_start_script
replace_in_place "$START_SCRIPT" "0755"
write_restart_script
replace_in_place "$RESTART_SCRIPT" "0755"

# Update insert_modules.sh in place (preserves overlay upper inode / symlink).
cat "$INSERT_MODULES" > "$TMP_WORK"
if ensure_hook_text "$INSERT_MODULES"; then
    replace_in_place "$INSERT_MODULES" "0755"
    info "Added 'sh /data/ssh/start_ssh.sh &' to $INSERT_MODULES (written in place)."
fi

if command -v sync >/dev/null 2>&1; then
    sync
fi

info ""
info "SSH hardening files installed successfully."
info "  Persistent keys      : $AUTH_KEYS"
info "  Session keys (ramfs) : ${ROOT}/.ssh/authorized_keys"
info "  Startup script       : $START_SCRIPT (flags: -s, NO blank-password flag, no -w)"
info "  Backups              : $BK_DIR"
info "  /etc/passwd          : untouched on purpose (libc_stubs.so overrides getpwnam anyway)"
info ""

if [ "$DO_RESTART" = "1" ]; then
    info "--restart requested: scheduling detached sshd restart in ~1 second."
    info "EXISTING SSH SESSIONS WILL DROP. Open a SECOND terminal and verify with verify_ssh.py."
    if [ "$ROOT" = "" ] && [ -x /sbin/busybox ]; then
        /sbin/busybox nohup /bin/sh /data/ssh/restart_secure.sh >/dev/null 2>&1 &
    elif command -v nohup >/dev/null 2>&1; then
        nohup /bin/sh "$RESTART_SCRIPT" >/dev/null 2>&1 &
    else
        /bin/sh "$RESTART_SCRIPT" >/dev/null 2>&1 &
    fi
else
    cat <<EOF
Next steps (keep your current root shell / UART session OPEN until key login is verified):
  1. Apply the new -s settings by restarting sshd DETACHED:
         sh $0 --restart
     (Do NOT run a bare 'killall sshd' inside an SSH session: it kills your own
      SSH connection too. --restart schedules a detached restart via nohup and
      sleeps 1 second so the command can return cleanly. If you are on UART
      serial, your serial console stays open.)
  2. Immediately test from a SECOND PC terminal:
         python3 verify_ssh.py --host <SPEAKER_IP> --port ${PORT} --identity ~/.ssh/l05g_ecdsa
     Or manually:
         ssh -o BatchMode=yes -o PreferredAuthentications=none -p ${PORT} root@<SPEAKER_IP> true
             (MUST fail with Permission denied)
         ssh -i ~/.ssh/l05g_ecdsa -o IdentitiesOnly=yes -o PreferredAuthentications=publickey -p ${PORT} root@<SPEAKER_IP> id
             (MUST print uid=0)
  3. Only AFTER both tests pass, close your previous session.
  If something fails, restore backed-up files from:
         sh $0 --revert $BK_DIR
EOF
fi
