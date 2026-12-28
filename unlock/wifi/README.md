# L05G Wi-Fi Software Root (`unlock/wifi/`)

Software-only root over Wi-Fi for **Xiaomi Mi Smart Speaker Lite (`L05G`)** on verified firmware build
`1.52.272222` (`cast_build_revision`, `build_version` `272222`). Turns a stock, unopened speaker into a rooted
speaker with **persistent, key-only Dropbear SSH on TCP port `2222`** (`-s`, never `-B`) that returns automatically
after every OS reboot.

- **No UART, no case opening, no soldering, no NAND flashing, no `saveenv`, no factory reset.**
- **Full step-by-step guide, chain explanation, troubleshooting and measured stats:**
  **[`docs/UNLOCKING-WIFI.md`](../../docs/UNLOCKING-WIFI.md)**
- UART / U-Boot alternative (works on any build, zero persistent flash writes for Method A):
  [`docs/UNLOCKING.md`](../../docs/UNLOCKING.md)

## Prerequisites (on your PC)

- Python 3.9+ and OpenSSH `ssh` / `ssh-keygen`.
- ARM cross-compiler `arm-linux-gnueabihf-gcc` (`sudo apt-get install gcc-arm-linux-gnueabihf`) — builds our
  freestanding `csrc/helper.c` into `<state-dir>/build/` at runtime. **No ELF files are stored in git.**
- Python dependencies (stock PyPI wheels, no patched forks):
  `pip install -r unlock/wifi/requirements.txt` (`aioquic==1.1.0`, `pychromecast==14.1.1`, `esprima==4.0.1`).
- PC and speaker on the same LAN without client isolation; stock Cast TCP `8008`/`8009` reachable.
- Optional `unicorn` is **not** installed by default and only affects an optional offline helper precheck
  (skipped automatically when absent).

## Quick start

Run from the repository root with dependencies installed. Replace `<SPEAKER_IP>` with your speaker's IP —
`--target-ip` is **required** (no default target IP is ever assumed).

```bash
# Root the speaker (preflight checks build 1.52.272222 first; default --attempts 4):
python3 unlock/wifi/l05g_root.py root --target-ip <SPEAKER_IP>

# Verify uid=0 ECDSA login, none-auth rejection, persistence hook, pristine dhcpcd/build.prop:
python3 unlock/wifi/l05g_root.py verify --target-ip <SPEAKER_IP>

# Root shell command (or omit `-- id` for interactive shell):
python3 unlock/wifi/l05g_root.py shell --target-ip <SPEAKER_IP> -- id

# Plain SSH with generated per-state ECDSA P-256 key:
ssh -i ~/.local/share/l05g-root/id_ecdsa -o IdentitiesOnly=yes \
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -p 2222 root@<SPEAKER_IP>

# Repository-wide key-only SSH verification:
python3 unlock/verify_ssh.py --host <SPEAKER_IP> --port 2222 \
    --identity ~/.local/share/l05g-root/id_ecdsa

# Clean rollback (removes only our hook, /data/ssh and our sshd; Wi-Fi config untouched):
python3 unlock/wifi/l05g_root.py uninstall --yes --target-ip <SPEAKER_IP>
# or:
python3 unlock/wifi/l05g_root.py --rollback --target-ip <SPEAKER_IP>

# Zero-network, zero-write plan preview:
python3 unlock/wifi/l05g_root.py root --target-ip <SPEAKER_IP> --dry-run
```

## Key behaviours and safety properties

- **Default state dir outside repo:** `--state-dir` defaults to `~/.local/share/l05g-root` (mode `0700`, override
  with `L05G_ROOT_STATE_DIR` or `--state-dir`). Fresh ECDSA P-256 client key (`id_ecdsa`) and local QUIC test
  certificate are generated per state dir; the Dropbear host key is generated **on the speaker** via `sshd_keys`.
  Never use Ed25519 keys (Dropbear 2016.74 does not support `ssh-ed25519`).
- **Key-only by construction:** Dropbear runs with `-s` (passwords disabled) and never `-B` (blank password) or
  `-w` (root lockout). `start_ssh.sh` runs `unset ANDROID_PROPERTY_WORKSPACE` so stock Dropbear passes the
  `stable-channel` gate **without modifying `build.prop`**, restores `/.ssh/authorized_keys` from `/data/ssh`
  (needed because `libc_stubs.so` sets `pw_dir="/"`), and **closes fds `3..9`** so Dropbear never inherits a
  `net_mgr` `flock` descriptor.
- **Probabilistic UAF — retries are normal:** `CVE-2021-38002` reclaim can miss and crash the browser, which
  auto-restarts in seconds (Cast `8008`/`8009` recover). `root` waits for browser ports and retries up to
  `--attempts` (default `4`, increase e.g. `--attempts 8` if needed). Root SSH is only accepted when
  `/data/ssh/.install_done` matches **this** run's unique timestamp **and** ECDSA login returns `uid=0`.
- **Clean rollback in one SSH session:** `uninstall --yes` / `--rollback` removes only lines containing
  `/data/ssh/start_ssh.sh` from `insert_modules.sh` (verified byte-for-byte before stopping anything, preserving
  any other hooks such as Hermes's), then removes `/data/ssh` and stops our `sshd` in **one final SSH script**
  (kill is the last command), checking that port `2222` closes and stays closed. If your current key is rejected
  by an orphan `sshd` from an interrupted run, run `root` once (reclaims the port via `stage2`) and then `uninstall --yes`.
- **Next steps without UART:** `unlock/backup_partitions.py` (read-only MTD data-area backup over SSH —
  `--identity ~/.local/share/l05g-root/id_ecdsa`) and `speaker/build-armhf.sh` → `speaker/deploy.sh` →
  `install-overlay.sh apply` all work over this SSH connection. `install-overlay.sh` does **not** touch
  `insert_modules.sh`, so root SSH survives Hermes installation and reboots — while masked stock Cast ports
  (`8008`/`8009`/`8443`) close, removing the Chromium 86 LAN attack surface (and preventing Wi-Fi exploit re-runs
  until stock Cast is restored; SSH itself is independent of Cast).
- **Reboot command:** use `ssh ... -p 2222 root@<SPEAKER_IP> 'sync; /system/bin/reboot'` (`/sbin/reboot` is a broken
  symlink exiting `127` and HTTP `/setup/reboot` returns `403`).

## Rebuilding and verifying bundled `data/` blobs

Bundled raw Thumb blobs and generated JS glue in `l05g_root_lib/data/` are built from the included `csrc/`
sources — no ELF, vendor script, or proprietary binary is stored in this directory:

```bash
python3 unlock/wifi/rebuild_data.py --check
python3 -m pytest unlock/tests/test_wifi_root.py -p no:cacheprovider
```

## Licenses and credits

Our `unlock/wifi/` code is **MIT** (`../../LICENSE`). The V8 `CVE-2021-30599` trigger skeleton pattern in
`l05g_root_lib/data/js_prelude.js` is adapted from `anvbis/chrome_v8_ndays` (**MIT**, Copyright (c) 2022 Anvbis) —
full MIT license notice in [`ATTRIBUTION.txt`](ATTRIBUTION.txt). Browser UAF **`CVE-2021-38002`** chain code is
original (vulnerability reported by `@__R0ng` of 360 Alpha Lab, crbug `1260940`); `CVE-2021-30599` was reported by
Manfred Paul (crbug `1234770`). DashCast (`appId 84912283`, by MadMod) is used solely via upstream `pychromecast`
`DashCastController` for its intended URL-loading purpose — DashCast is not exploited and not bundled. Full
license and attribution matrix: [`../../THIRD_PARTY.md`](../../THIRD_PARTY.md).
