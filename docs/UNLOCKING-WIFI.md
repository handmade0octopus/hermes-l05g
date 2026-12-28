# Wi-Fi Software Root for Xiaomi L05G (`unlock/wifi/`) — No UART, No Soldering

This guide covers **wireless software root** on the Xiaomi Mi Smart Speaker Lite (`L05G`) over Wi-Fi/Cast:
starting from a **completely stock, unopened speaker** on your local network, it obtains `uid=0` and installs
a **persistent, key-only Dropbear SSH server on TCP port `2222`** that comes back automatically on every OS boot.

No case opening, no 3.3 V UART adapter, no soldering, no NAND flashing, no U-Boot `saveenv`, and no factory reset.

- **Tool directory:** [`../unlock/wifi/`](../unlock/wifi/) (runs entirely from your PC).
- **Verified firmware build:** `cast_build_revision = 1.52.272222` (`build_version = 272222`, `stable-channel`, `Chromium 86.0.4240.121` / V8 `8.6.395.52`).
  The tool checks this build via `/setup/eureka_info` **before** running any exploit code and refuses other builds unless you explicitly pass `--allow-untested-build`.
- **Prefer UART or have a different firmware build?** Use the non-flashing U-Boot ramfs + overlay methods in [`UNLOCKING.md`](UNLOCKING.md). Everything after root SSH is installed (`backup_partitions.py`, `verify_ssh.py`, `harden_ssh.sh`, `speaker/deploy.sh`, `speaker/install-overlay.sh`) is identical regardless of which method gave you root.
- **License:** MIT (like the rest of this repository). Third-party attributions and CVE credits are listed in [Licenses, CVE credits and third-party components](#11-licenses-cve-credits-and-third-party-components) and in `THIRD_PARTY.md`.

> **Only run this on a speaker you own (or have the owner's explicit prior permission to modify).**
> Rooting can break manufacturer cloud services, changes warranty coverage for damage caused by your
> modification, and writes to persistent UBIFS overlay/data state. Statutory consumer warranty rights for
> pre-existing defects unrelated to modification (for example Polish Civil Code Art. 558-559 and EU consumer
> sale-of-goods rules) are separate from manufacturer warranty terms and depend on local law; damage caused by
> your own modification (such as corrupted NAND) is not a pre-existing defect. Never run this tool against
> other people's speakers on a shared or public network, and never target vendor cloud servers or other users'
> accounts. This chain uses public 2021 n-day vulnerabilities (`CVE-2021-30599` and `CVE-2021-38002`), not a
> newly disclosed zero-day, and ships no Xiaomi firmware binaries. For the full risk discussion, legal and
> authorized-use scope and why leaving stock Chromium 86 on Wi-Fi is itself dangerous, read
> [`SECURITY.md`](SECURITY.md) sections 6-8 and the root [`README.md`](../README.md#legal-scope-and-responsible-use)
> legal section.

---

## Contents

1. [What it installs and what it never touches](#1-what-it-installs-and-what-it-never-touches)
2. [Prerequisites on your PC](#2-prerequisites-on-your-pc)
3. [Quick start (5 commands)](#3-quick-start-5-commands)
4. [CLI reference](#4-cli-reference)
5. [What to expect: probabilistic UAF, retries and measured timings](#5-what-to-expect-probabilistic-uaf-retries-and-measured-timings)
6. [Persistence across reboots and clean reboot commands](#6-persistence-across-reboots-and-clean-reboot-commands)
7. [Uninstall / rollback to stock SSH state](#7-uninstall--rollback-to-stock-ssh-state)
8. [Backups and installing the Hermes speaker software](#8-backups-and-installing-the-hermes-speaker-software)
9. [How the exploit chain works (technical deep dive)](#9-how-the-exploit-chain-works-technical-deep-dive)
10. [Troubleshooting](#10-troubleshooting)
11. [Licenses, CVE credits and third-party components](#11-licenses-cve-credits-and-third-party-components)
12. [Further reading](#further-reading)

---

## 1. What it installs and what it never touches

### What gets installed on the speaker

| Path on speaker | Persistence | Purpose |
|---|---|---|
| `/data/ssh/authorized_keys` | UBIFS (`/data`, survives reboot) | Your freshly generated ECDSA P-256 public key (mode `0600`). |
| `/data/ssh/dropbear_ecdsa_host_key` | UBIFS (`/data`, survives reboot) | Per-device ECDSA host key generated **on your speaker** by `/system/usr/bin/sshd_keys -t ecdsa -s 256` (never a shared host key from git). |
| `/data/ssh/start_ssh.sh` | UBIFS (`/data`, survives reboot) | Key-only launcher: `unset ANDROID_PROPERTY_WORKSPACE`, closes inherited fds `3..9`, restores `/.ssh/authorized_keys`, `exec /system/usr/bin/sshd -R -r /data/ssh/dropbear_ecdsa_host_key -s -p 2222 -E ...`. |
| `/data/ssh/insert_modules.sh.orig` | UBIFS (`/data`, survives reboot) | **On-device only** reference copy of the pre-hook `insert_modules.sh` (created on your speaker at install time — **no vendor script is bundled in git**). |
| `/data/ssh/dropbear.log` and install logs | UBIFS (`/data`, survives reboot) | Dropbear and stage2 logs for diagnostics. |
| `/usr/bin/insert_modules.sh` (via `/system` overlay upperdir `/cache/.system.overlay/usr/bin/insert_modules.sh`) | UBIFS overlay (survives reboot) | Exactly **one** appended line: `sh /data/ssh/start_ssh.sh >> /data/ssh/dropbear.log 2>&1 &`. Written in place (preserves inode and overlay upper layer). |
| `/.ssh/authorized_keys` | RAM (`/` is ramfs — recreated by `start_ssh.sh` at every boot) | Required because `/lib/libc_stubs.so` overrides `getpwnam("root")` to `pw_dir="/"` on this device. |

### What it explicitly NEVER does

- **Never runs Dropbear with `-B` or `-G`** (blank-password auth). It always runs with `-s` (password auth disabled, public key required) and never with `-w` (which would also block root public-key logins). It verifies at the end of every install that unauthenticated `none` login is rejected and ECDSA `publickey` login returns `uid=0(root)`.
- **Never modifies `/system/build.prop`.** Stock `build.prop` stays byte-identical to `/system.ro/build.prop` (`ro.product.release.track=stable-channel`). Stock Dropbear refuses to start when `stable-channel` is visible in the Android property workspace; `start_ssh.sh` handles this with `unset ANDROID_PROPERTY_WORKSPACE` **for the `sshd` child process only** (verified both in QEMU and on hardware).
- **Never touches Wi-Fi configuration.** `/data/wifi/wpa_supplicant.conf` is not read for content or written; its MD5 is unchanged across install, repeat install and rollback. Never runs Wi-Fi scans or interface reconfiguration.
- **Never flashes or erases NAND/MTD partitions, never touches U-Boot environment or `saveenv`, never factory-resets.** The only persistent system-file change is overlay upperdir content on UBIFS (`/data/ssh` and `/usr/bin/insert_modules.sh` overlay) plus `/chrome` tmpfs staging files that are cleaned up.
- **Restores `/etc/dhcpcd/adjust_resolv_conf_priority` byte-for-byte** from the speaker's own read-only squashfs `/system.ro/etc/dhcpcd/adjust_resolv_conf_priority` with exact stock mode `0700` and owner `1013:1013` — the tool never ships a copy of Xiaomi's script.
- **Generates keys locally and privately.** Client ECDSA keys and local QUIC test certificates live in `--state-dir` (default `~/.local/share/l05g-root` with mode `0700`, **outside the git repository**). Private keys are never printed, never committed and never uploaded anywhere.
- **Clears `flock` inheritance in Dropbear.** Root escalation triggers `net_mgr`, which runs a `flock` wrapper on `/tmp/resolv.conf.lock`. `flock` does not set `FD_CLOEXEC`, so a daemon started under that wrapper would otherwise inherit and hold that file lock for its entire lifetime — blocking later escalation runs. `start_ssh.sh` closes inherited fds `3..9` before `exec sshd` so the Dropbear daemon holds **zero** lock fds (verified live by checking `/proc/<pid>/fd` and `/proc/locks`).

---

## 2. Prerequisites on your PC

Run the tool from your PC (Linux tested; macOS/other Unix-like hosts with OpenSSH and an ARM cross-compiler should work the same).

1. **Python 3.9+** (tested with Python 3.12 and 3.13.5 in clean virtual environments).
2. **OpenSSH client tools** on `PATH`: `ssh` and `ssh-keygen` (plus `openssl` optional — the tool falls back to Python `cryptography` for its temporary self-signed QUIC test certificate if `openssl` is not present).
3. **ARM 32-bit cross-compiler** on `PATH`: `arm-linux-gnueabihf-gcc` (or `arm-linux-gnueabi-gcc`).
   - Debian/Ubuntu: `sudo apt-get install gcc-arm-linux-gnueabihf`
   - The freestanding ARM helper (`csrc/helper.c`, `-nostdlib`, direct Linux `svc` syscalls, custom `csrc/helper.ld` linker script, **no libc**) is compiled on your PC into `<state-dir>/build/` at runtime. You can also pass `--cross-gcc /path/to/arm-linux-gnueabihf-gcc` or supply `--helper-path <elf>`.
   - Nothing is cross-compiled for the browser-stage blobs at exploit time: flat Thumb `.bin` blobs and helper JS are prebuilt in `l05g_root_lib/data/` from the included `csrc/` sources (rebuildable byte-for-byte with `rebuild_data.py` — see below). **Zero ELF binaries are stored in git.**
4. **Python packages** from `unlock/wifi/requirements.txt` (exact pins, all stock PyPI wheels, no custom patched packages):

   ```bash
   cd <repo-root>
   python3 -m venv .venv-wifi
   . .venv-wifi/bin/activate
   pip install -r unlock/wifi/requirements.txt
   ```

   Contents of `requirements.txt`:

   ```text
   aioquic==1.1.0
   pychromecast==14.1.1
   esprima==4.0.1
   ```

   - `aioquic==1.1.0` is stock PyPI (all wheel file hashes verified against upstream `RECORD`) and provides `QuicProtocolVersion.DRAFT_29` required by Chromium 86 `QuicTransport`. Do not substitute a different major version blindly — WebTransport draft version support is build-specific.
   - `pychromecast==14.1.1` provides upstream `pychromecast.controllers.dashcast.DashCastController` used for the standard Cast launch.
   - `esprima==4.0.1` is used for optional local JavaScript syntax checking (`uaf_js.py` handles `ImportError` gracefully).
   - **`unicorn` is deliberately NOT in `requirements.txt`.** It is only used by an optional offline syscall-emulation self-test of `helper.elf`; when `unicorn` is not installed that self-test reports `skipped` and everything proceeds normally. (Upstream Unicorn engine `COPYING` is **GPL-2.0** despite wheel metadata strings; we keep default installs free of GPL libraries.)

5. **Network position:** your PC and the speaker must be on the same reachable LAN/subnet:
   - Speaker TCP `8008` (Cast HTTP `/setup/eureka_info` and app launch) and TCP `8009` (Cast v2 TLS) must be reachable from your PC (stock defaults — open on an unrooted L05G).
   - The speaker must be able to open HTTP connections **back to your PC** on automatically chosen free ephemeral TCP ports (for the `UL` OOB POST leak, payload script and `helper.elf` download) and UDP to your PC for QUIC (`QuicTransport` draft-29). By default the tool picks free ports automatically (`--http-port 0`, `--lab-port 0`, `--quic-port 0`). Avoid strict client-isolation / AP-isolation between PC and speaker; local firewalls on your PC must allow inbound connections from the speaker to those temporary ports.

Optional maintainer check — rebuilding the bundled raw `data/` artifacts from `csrc/` sources (requires `arm-linux-gnueabihf-gcc`, `objcopy`, `readelf`, `nm`, `as`, `ld`):

```bash
python3 unlock/wifi/rebuild_data.py --check   # verifies byte-identical rebuild without touching data/
```

---

## 3. Quick start (5 commands)

All commands below run on your PC from the repository root with `.venv-wifi` activated.

Replace `<SPEAKER_IP>` with your speaker's LAN IP address. There is **no default target IP** — `--target-ip` is required for every live command, which prevents accidentally running against the wrong device on your network.

```bash
# 1. Obtain persistent key-only root SSH (runs exploit + retries, default --attempts 4):
python3 unlock/wifi/l05g_root.py root --target-ip <SPEAKER_IP>

# 2. Verify uid=0 key login, none-auth rejection, persistence hook, pristine dhcpcd/build.prop:
python3 unlock/wifi/l05g_root.py verify --target-ip <SPEAKER_IP>

# 3. Run a one-off root command (or omit `-- id` for an interactive root shell):
python3 unlock/wifi/l05g_root.py shell --target-ip <SPEAKER_IP> -- id

# 4. Plain OpenSSH login with your per-install ECDSA key (default state dir):
ssh -i ~/.local/share/l05g-root/id_ecdsa -o IdentitiesOnly=yes \
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -p 2222 root@<SPEAKER_IP>

# 5. Verify with the repository's standard SSH checker (none must FAIL, publickey uid=0 must PASS):
python3 unlock/verify_ssh.py --host <SPEAKER_IP> --port 2222 \
    --identity ~/.local/share/l05g-root/id_ecdsa
```

To preview what `root` would do without touching the network or disk at all:

```bash
python3 unlock/wifi/l05g_root.py root --target-ip <SPEAKER_IP> --dry-run
```

### Manual SSH client notes (Dropbear 2016.74)

- **Use ECDSA P-256 (`ecdsa-sha2-nistp256`) keys.** `l05g_root.py` generates `id_ecdsa` (`ssh-keygen -t ecdsa -b 256`) automatically and requires ECDSA in `authorized_keys`.
- **Ed25519 is NOT supported** by this Dropbear build (`Pubkey auth attempt with unknown algo`). Do not point `--key` at an Ed25519 key — `l05g_root.py` will fail key generation/verification and refuse to proceed with a non-ECDSA `authorized_keys`.
- **RSA keys** only work with legacy SHA-1 `ssh-rsa` signatures, requiring `-o PubkeyAcceptedAlgorithms=+ssh-rsa` on modern OpenSSH — avoid RSA, use the generated ECDSA key.
- Port `22` on stock L05G is not used by this tool; root SSH is on **`2222`**. Never forward port `2222` to the Internet on your router.

---

## 4. CLI reference

Tool entry point: `unlock/wifi/l05g_root.py`. Subcommands (`root` is also the default when running top-level flags such as `--rollback`):

| Subcommand | Purpose |
|---|---|
| `root --target-ip IP` | Obtain persistent root SSH (idempotent: if `root_ssh_ok` already succeeds with your key, runs `verify` and exits without re-exploiting unless `--force` is passed). Runs preflight build check, compiles `helper`, runs up to `--attempts` attempts, checks `.install_done` marker of **this** attempt, cleans its own temporary files, and runs `verify`. |
| `verify --target-ip IP` | Checks TCP `2222` open, ECDSA `uid=0` login, `none` auth rejected, `.install_done` present, `insert_modules.sh` hook count == 1, `/etc/dhcpcd/adjust_resolv_conf_priority` md5 identical to `/system.ro` and mode `0700` `1013:1013`, `/system/build.prop` md5 identical to `/system.ro/build.prop`, and all matching `sshd` processes owned by `uid=0` with a valid parent. Prints `verify OVERALL: True` and exits `0` only if all pass. |
| `shell --target-ip IP [-- cmd ...]` | Interactive root shell (no `cmd`) or runs `ssh ... '<cmd>'` (non-interactive, `BatchMode=yes` when a command is given). |
| `uninstall --yes --target-ip IP` | Clean rollback (see [Section 7](#7-uninstall--rollback-to-stock-ssh-state)). Refuses without `--yes` (or `--rollback`). |
| `root --rollback --target-ip IP` (or `--rollback --target-ip IP`) | Alias for rollback. |
| `prepare-stage --target-ip IP` | Offline/local build only: generates fresh local ECDSA key, stage2 script and `helper.elf` under `--state-dir` **without contacting the speaker** (compiles locally with cross-gcc). |

### Important options (on `root` / common options)

| Flag | Default | Meaning |
|---|---|---|
| `--target-ip` | **required** (no default) | Speaker IPv4/IPv6 address. |
| `--state-dir DIR` | `~/.local/share/l05g-root` (or env `L05G_ROOT_STATE_DIR`) | Private directory (created `0700`) for `id_ecdsa`, QUIC cert, per-attempt logs in `logs/`, `stats.jsonl` and compiled `helper.elf`. Outside repo by default. |
| `--key PATH` | `<state-dir>/id_ecdsa` | Explicit SSH private key (its `.pub` must be ECDSA P-256). |
| `--attempts N` (`--retries`) | `4` | Maximum full exploit attempts per CLI invocation. |
| `--force` | off | Run exploit even if root SSH already works with your key (tests repeat install / key rotation). |
| `--root-timeout SECONDS` | `90` | Per-attempt timeout waiting for verified root SSH **after** `run_exploit_once` returns (it does **not** bound total pre-ROP exploit runtime — a stalled `UL`/QUIC/Mojo phase inside `runner` can take `~35–220 s` before the attempt ends and retry begins). |
| `--server-ip IP` | auto (UDP route lookup `getsockname()`, sends zero packets) | Your PC's IP reachable by the speaker. |
| `--quic-port` / `--http-port` / `--lab-port` | `0` (auto free port) | Override local QUIC UDP / OOB+helper HTTP / page-lab HTTP ports. |
| `--allow-untested-build` | off | Bypass refusal on `cast_build_revision != 1.52.272222` (**at your own risk** — hardcoded ROP gadgets/vtable offsets are build-specific). |
| `--skip-preflight` | off | Skip `eureka_info` HTTP fetch (then Cast `uuid` may fall back and DashCast launch may still need correct target info — normally leave preflight on). |
| `--cross-gcc PATH` / `--helper-path ELF` | auto | Explicit cross-compiler binary or prebuilt helper ELF. |
| `--deps-dir DIR` | empty (normal `pip` packages) | Optional extra Python `site-packages` path for non-standard installs (not needed after normal `pip install -r`). |
| `--dry-run` | off | Print JSON action plan only — zero sockets, zero `ssh` subprocesses, zero filesystem writes. |

---

## 5. What to expect: probabilistic UAF, retries and measured timings

### Why unlock is not 100% single-shot

The chain crosses two processes and a probabilistic heap groom in the browser's network process:

1. **Renderer V8 type confusion (`CVE-2021-30599`)** gives arbitrary read/write and native code execution inside the renderer. This stage is very reliable.
2. **Browser-process `ebCS_B` base discovery via `UL` OOB** uses non-crashing small POST leaks (8192-byte bodies) scored against strict vtable offsets and requires agreement across two independent batches. This typically completes in ~25–40 seconds (helper fetch is observed ~32–41 s from attempt start).
3. **`QuicTransport` UAF reclaim (`CVE-2021-38002`)** frees a 424-byte `QuicTransportStream` (glibc chunk size `0x1b0`) that is still referenced by `session->incoming_unidirectional_streams_`, then reclaims that chunk with 424-byte QUIC stream slices. Natural tcache/fastbin state varies from boot to boot and browser restart to browser restart:
   - On a good reclaim, the fake object lands on `B`, the ROP chain runs, `helper.elf` is fetched over HTTP and escalates via `net_mgr`, and key-only root SSH comes up shortly after.
   - On a reclaim miss, the browser network process can dereference mismatched memory and **crash the browser**. On L05G, Android `init` / Cast stack restarts the browser automatically and TCP `8008`/`8009` come back within seconds. The tool waits for `8008`/`8009` before the next attempt (`wait_for_browser_ports`) and retries automatically up to `--attempts`.

**A failed first attempt does not mean your speaker is broken or bricked.** Browser restarts are expected during probabilistic exploitation; Wi-Fi credentials and persistent storage are untouched. Give the default `--attempts 4` (or higher, e.g. `--attempts 8`, if your unit needs more tries) a chance to finish.

### Protection against false success from an older `sshd`

`root` does not accept "port 2222 answered `uid=0`" as proof that **this** run succeeded. `stage2` writes the current run's unique timestamp `ts` into `/data/ssh/.install_done`, and the runner's probe requires both `uid=0` with your key **and** `.install_done` equal to that exact `ts`. An older surviving `sshd` (for example from an earlier interrupted experiment) therefore cannot fake a successful install. If an old `sshd` with different keys is squatting on port `2222`, `stage2` (running as root from `net_mgr`, not via SSH) kills stale `sshd` processes on `-p 2222` before starting the fresh daemon.

### Measured results on hardware (build `1.52.272222`)

All measurements below are **[HW-VERIFIED on build `1.52.272222`]** on a stock `stable-channel` speaker over Wi-Fi from a Linux PC with stock PyPI `requirements.txt` installed in a clean venv (`unicorn` absent, so its optional precheck reported `skipped` in every run — its emulation of `helper` was verified separately as `passed` in a throwaway venv and is not needed).

**Controlled benchmark — `N = 5` clean end-to-end cycles** on the final frozen package code (each cycle preceded by `uninstall --yes` back to non-rooted stock SSH state, and each `root` given a **brand-new `--state-dir` with a freshly generated ECDSA client key** and `--attempts 4`):

| Metric | Measured result |
|---|---|
| Cycles reaching verified root SSH (`verify OVERALL: True`) | **5 / 5 (100%)**, **0** recovery runs needed |
| First-try (`attempt 1`) successes | **5 / 5 (100%)** — attempt counts `[1, 1, 1, 1, 1]` |
| Attempts distribution across the 5 cycles | 5 attempts total → 5 successful root installs |
| `root` outer CLI wall time (includes compile, `verify`, SSH probes) | **min 47.01 s / median 48.62 s / mean 53.44 s / max 71.54 s** (per cycle: `51.65`, `48.62`, `71.54`, `48.36`, `47.01` s) |
| Internal `cli_total_seconds_so_far` at success | min `44.71` s / median `46.30` s / mean `51.16` s / max `69.37` s |
| Per-attempt helper HTTP fetch (browser shell exec) in benchmark | `min 33.55 s / median 34.83 s / max 58.18 s` from attempt start (exact values `33.55, 34.36, 34.83, 37.89, 58.18` s) |
| `uninstall --yes` wall time per cycle | **min 4.21 s / median 4.50 s / mean 4.52 s / max 4.88 s** — all returned `rc=0`, `DSSH_GONE`, `RB_PREPARED`, `port 2222 closed and stayed closed: True` |
| `insert_modules.sh` after every rollback | Byte-identical to read-only `/system.ro/usr/bin/insert_modules.sh` (`1457 B`, sha256 match verified on every uninstall) |
| Post-install `verify` | `verify OVERALL: True` in all cycles (`uid=0` ECDSA, `none` rejected, hook count `1`, `dhcpcd` and `build.prop` == `/system.ro`) |
| `lock_fds` on all `sshd` on port 2222 | **0** in every cycle (no `/proc/<pid>/fd` or `/proc/locks` reference to `resolv.conf.lock`) |
| Wi-Fi config MD5 before vs after all cycles | Identical every cycle |

**Broader picture — all 10 `root` CLI invocations on the exact same final frozen code** (including harder non-benchmark scenarios above, with default `--attempts 4`):

| Scenario | Runs | Result | Outer CLI wall times |
|---|---|---|---|
| Clean cycles from `uninstall` (the N=5 benchmark above) | 5 | 5/5 success, all on attempt 1 | `47.01–71.54 s` (median `48.62 s`) |
| Reclaim from a pre-existing **orphan `sshd` on 2222** rejecting our key (`lock_fds=0` orphan holding only TCP, `authorized_keys` already deleted) | 1 | Success on **attempt 1**; stage2 stale-`sshd` loop killed the orphan (`old_5770_dead=True`), new listener `PPid=1` | `51.56 s` (`cli_total` `48.82 s`) |
| Fresh re-root after explicit rollback with another fresh key (`st_rb2`) | 1 | Success on **attempt 1**, `uid=0` | `79.11 s` |
| Clean root from non-rooted state (`st_force`) | 1 | Success on **attempt 1**, `uid=0` | `48.46 s` (`cli_total` `46.19 s`) |
| Repeat `root --force` **while old `sshd` still alive** | 1 | Success on **attempt 2** (attempt 1 missed at `218.18 s`; attempt 2 `43.48 s`); old `sshd` PIDs verified dead, new listener `lock_fds=0` | `264.48 s` total |
| Clean default-state install later in session | 1 | Success on **attempt 3 of 4** (attempt 1 `ebCS_B=None` timeout after `118.2 s`; attempt 2 browser crash auto-recovered after `195.0 s`; attempt 3 succeeded in `44.69 s`) | `360.55 s` total |
| **Combined 10-run total on final frozen code** | **10** | **10/10 (100%) root success; 8/10 (80%) on attempt 1; 9/10 (90%) within 2 attempts; max 3 of 4 attempts used; 0 total failures** | min `47.01 s` / median `51.61 s` / mean `107.14 s` / max `360.55 s` |

Earlier pre-freeze acceptance runs of the identical exploit/stage path (before the stale-kill shell loop cleanup) also gave Run A `52.71 s` (1 attempt) and Run B `47.10 s` (1 attempt), and an earlier 5-run sequence gave 5/5 root SSH within ≤4 attempts (attempt counts `1, 1, 2, 3, 4`, cumulative walls `44.98 / 50.01 / 102.12 / 146.82 / 190.37 s`).

**How to read these numbers honestly:**
- A small-sample `5/5` first-try benchmark on one unit and one evening does **not** guarantee 100% first-try on every speaker or every reboot state. Treat **`~50–55 s` (median wall) as typical first-try unlock time**, `~80–220 s` when an early attempt stalls in exploit stages, and up to **`~4–6 minutes`** worst-case budget for the default `--attempts 4` to exhaust (or succeed on attempt 3–4 after browser auto-restarts). If you are automating provisioning, allow a timeout of at least 10 minutes and/or higher `--attempts` (e.g. `--attempts 8`).
- Reclaim misses and browser crashes during retries are a normal part of probabilistic UAF exploitation, not a sign of flash/NAND damage — all persistent configuration (Wi-Fi, `build.prop`, `dhcpcd` script) was byte-identical after every run above.

### `stats.jsonl` fields

Every `root` attempt appends one JSON line to `<state-dir>/stats.jsonl` (no keys, no Wi-Fi data):

- `ts`: stage timestamp of the attempt.
- `attempts_in_this_cli_call`: which attempt number in this CLI invocation (1 = first try).
- `success`: whether verified root SSH with `.install_done == ts` came up and passed `verify`.
- `attempt_wall_seconds`: wall seconds of this attempt (from attempt setup start to root SSH or timeout).
- `attempt_start_to_helper_fetch_seconds`: seconds from attempt start until speaker's browser fetched `helper.elf` over HTTP (proof of browser-context shell code execution).
- `attempt_rop_to_root_ssh_seconds`: seconds after runner finished ROP stage until root SSH probe succeeded.
- `helper_rc`: exit status reported back over HTTP by `helper` (`0` = clean completion, `15` = `dumpstate` child wait timeout, etc.).
- `cli_total_seconds_so_far`: total wall seconds since `root` started (includes earlier failed attempts, so for `attempts_in_this_cli_call > 1` this is cumulative CLI time).
- `ebCS_B`: measured browser `cast_shell` base address for that run (randomized per browser process start).

---

## 6. Persistence across reboots and clean reboot commands

After a successful `root` install, Dropbear on port `2222` survives:

- **OS reboots** — started by the `/usr/bin/insert_modules.sh` overlay hook on every normal boot (before browser/Cast comes up or independently of it). No exploit re-run needed.
- **Browser crashes and browser restarts** — Dropbear is a separate daemon parented to PID `1` (`PPid=1`), not a child of the renderer or `cast_shell`.
- **Power cycles** (unplug/replug) — persistent state lives on UBIFS `/data` and `/cache` overlay.

### Measured reboot return time

**[HW-VERIFIED on build `1.52.272222`]** on the final default-state install (rebooted via `ssh ... 'sync; /system/bin/reboot'`, PC polling TCP ports and non-blocking key SSH every ~0.5 s):

| Metric (seconds relative to `t0` just before reboot command) | Measured |
|---|---|
| TCP port `2222` stops accepting connections (old `sshd` goes down) | First closed TCP poll at **`0.564 s`** (`t_s=0.564` sample; down-event marker logged at `2.068 s`) |
| Root SSH `uid=0` returns automatically with ECDSA key — **no exploit run** | **`t_root_ssh_up_s = 18.62 s`** after `t0`, when kernel `/proc/uptime` was **`15.36 s`** (~15.4 s after kernel start) |
| Stock Cast TCP `8008` and `8009` both back open (reference comparison) | **`t_cast_up_s = 27.51 s`** — Dropbear root SSH comes up **before** stock Cast |

The reboot was performed twice consecutively on that install: both reboots returned to `uid=0` key-only root SSH automatically (timing table above is from the second reboot with immediate non-blocking polling; the first run's driver blocked on the reboot SSH call and only polled after port `2222` had already reopened, still independently confirming `uid=0` at `/proc/uptime = 137.93 s`).

Post-reboot state verified in full (`all_post_reboot_ok = True`, `verify OVERALL: True`):
- Listener `sshd` `PPid = 1`, `cmdline` = `/system/usr/bin/sshd -R -r /data/ssh/dropbear_ecdsa_host_key -s -p 2222 -E`, `Uid` `0` for all processes; `start_ssh.sh` has `-s` and `unset ANDROID_PROPERTY_WORKSPACE`, **no `-B`**.
- `none` (unauthenticated) auth **rejected**; `lock_fds = 0` (no `sshd` fd points to `/tmp/resolv.conf.lock`).
- `insert_modules.sh` hook count **1**; `dhcpcd` script md5 equals `/system.ro` and mode/owner `-rwx------ 1013:1013`; `build.prop` md5 equals `/system.ro`; Wi-Fi config md5 equals pre-install baseline.
- `/data/chrome/tmp` contained **only** the normal system file `mic_mute_state` — no leftover `.ds*`, `.s*.sh`, `.hr`, rollback script or verify files.

### How to reboot cleanly (important L05G quirks)

Run from your PC over root SSH:

```bash
ssh -i ~/.local/share/l05g-root/id_ecdsa -o IdentitiesOnly=yes \
    -p 2222 root@<SPEAKER_IP> 'sync; /system/bin/reboot'
```

Three reboot methods on stock L05G do **not** work as expected (measured on hardware):

- `/sbin/reboot` is a broken symlink to `/sbin/toolbox` and exits `127` — **use `/system/bin/reboot`**.
- HTTP `POST/GET http://<SPEAKER_IP>:8008/setup/reboot` returns **`403` (auth required)** on this build.
- Cast platform message `{"type": "REBOOT"}` to `urn:x-cast:com.google.cast.receiver` was **ignored** by the stock receiver on this build during testing (uptime did not reset). If SSH is unreachable and you must hard-reboot, physically unplug and replug the **power adapter** (not the factory reset button — never press factory reset).

---

## 7. Uninstall / rollback to stock SSH state

To remove the Wi-Fi root SSH installation and close port `2222`:

```bash
# Explicit uninstall subcommand (requires --yes):
python3 unlock/wifi/l05g_root.py uninstall --yes --target-ip <SPEAKER_IP>

# Equivalent top-level or subcommand rollback flag:
python3 unlock/wifi/l05g_root.py --rollback --target-ip <SPEAKER_IP>
python3 unlock/wifi/l05g_root.py root --rollback --target-ip <SPEAKER_IP>
```

If you installed with a non-default `--state-dir` or `--key`, pass the **same** `--state-dir` (or `--key`) so rollback authenticates with the matching key:

```bash
python3 unlock/wifi/l05g_root.py uninstall --yes --target-ip <SPEAKER_IP> \
    --state-dir /path/to/your/state-dir
```

### Exact rollback procedure and guarantees

1. Verifies root SSH works with your key on port `2222` (refuses and makes **zero** changes if key SSH does not work).
2. Reads `/system/usr/bin/insert_modules.sh`, removes **only** lines containing `/data/ssh/start_ssh.sh` (`filter_hook_lines`), leaving every other line (including any Hermes `start-wake.sh` hook or other admin customizations) untouched, writes it back in place (`0755`, `0:0`), and **re-reads and verifies byte-for-byte equality and absence of our hook** before touching any daemon. On stock systems where nothing else edited `insert_modules.sh`, the resulting file is byte-identical to `/system.ro/usr/bin/insert_modules.sh` (sha256 printed in rollback output).
3. Executes **one single final script** in **one last SSH session** (transferred base64-decoded to a temporary script file and run with stdin `</dev/null`):
   - collects PIDs of processes whose `/proc/<pid>/comm` contains `sshd` or `dropbear` **and** whose `cmdline` contains `-p <ssh_port>` as an exact port number (not prefix-trapping `22220`) using shell builtins + `cat` (no dependency on `tr` or minimal-PATH tools);
   - removes `/data/ssh` and exploit temp files (`/data/chrome/tmp/.hr`, `.ds*`, numeric `.s<ts>.sh`), removes `/.ssh/authorized_keys` **only if** its content exactly matches your public key, removes its own temporary script file, and runs `sync`;
   - prints `DSSH_GONE` and `RB_PREPARED`;
   - runs `kill -9` on the collected `sshd` PIDs **as the very last action** (this drops your current SSH connection too — expected).
4. On the PC, `rollback` polls TCP `2222` and only reports success when the port closes **and stays closed** (checked repeatedly over a multi-second window, proving the listener is gone rather than just one session dropping).

**Why cleanup and kill are in one session:** deleting `authorized_keys` in an earlier SSH connection and then opening a *second* SSH connection to kill `sshd` fails `Permission denied (publickey)` — leaving an unmanageable orphan `sshd` listener running with deleted on-disk keys. Doing both in one final session makes that failure mode impossible.

### If rollback refuses because your SSH key is not accepted (orphan `sshd`)

If an earlier interrupted run left a listener on port `2222` that rejects your current key, `uninstall` refuses to make partial changes. Reclaim it first — `stage2` uses the speaker-local escalation channel (not SSH on 2222) and replaces stale listeners:

```bash
python3 unlock/wifi/l05g_root.py root --target-ip <SPEAKER_IP> --attempts 4
python3 unlock/wifi/l05g_root.py uninstall --yes --target-ip <SPEAKER_IP>
```

After rollback completes, port `2222` is closed, no startup hook for our SSH remains in `insert_modules.sh`, `/data/ssh` is removed, and Wi-Fi settings and Cast (`8008`/`8009`) are untouched.

---

## 8. Backups and installing the Hermes speaker software

Once `l05g_root.py verify` reports `OVERALL: True`, you have standard `uid=0` SSH on port `2222` with an ECDSA key — every PC-side tool in `unlock/` and `speaker/` works over it **without UART**:

### 8.1 Verify SSH and back up partitions (no UART needed for Linux MTD dumps)

```bash
# 1. Independent key-only SSH verification (none must fail, ECDSA publickey uid=0 must pass):
python3 unlock/verify_ssh.py --host <SPEAKER_IP> --port 2222 \
    --identity ~/.local/share/l05g-root/id_ecdsa

# 2. Read-only Linux MTD partition backup over SSH (streams dd via ssh stdout — no SFTP/scp):
python3 unlock/backup_partitions.py \
    --host <SPEAKER_IP> --port 2222 \
    --identity ~/.local/share/l05g-root/id_ecdsa \
    --out ./l05g-backup
```

- `backup_partitions.py` is **read-only** on flash (`dd if=...` with no `of=`, `cat /proc/mtd`, `md5sum`/`sha256sum`, `sync`) and writes only to `--out` on your PC with a `manifest.json` and `SHA256SUMS.txt` and exact size/checksum verification.
- **Limit of SSH MTD dumps:** Linux `/dev/mtdN` nodes return the data area **without OOB/spare bytes**. For a bit-exact raw `mtd0` (bootloader) dump including OOB, use the U-Boot UART `nand read.raw` + `serial_console.py md-dump` procedure in [`UNLOCKING.md` §8.3](UNLOCKING.md#83-bit-accurate-raw-mtd0-backup-from-u-boot-nand-readraw--md-dump). Linux MTD backups of `mtd1`–`mtd7` do not require UART.
- **Keep backups strictly private and offline.** They contain your Wi-Fi PSK, MAC addresses, factory calibration and account/device tokens. Never upload them to GitHub or Hugging Face and never flash another speaker's `mtd6` onto yours.

### 8.2 Compatibility with `harden_ssh.sh` and Hermes `insert_modules.sh` hooks

- `unlock/wifi/` already installs hardened Dropbear (`-s`, ECDSA P-256, `/.ssh/authorized_keys` copy, `unset ANDROID_PROPERTY_WORKSPACE`, fd closing) and passes `verify_ssh.py`. Running `harden_ssh.sh` afterwards is **optional**, and it is compatible: `harden_ssh.sh` checks `grep -F '/data/ssh/start_ssh.sh' /usr/bin/insert_modules.sh` and does **not** add a duplicate hook.
- Likewise, adding Hermes's own `/data/hermes/start-wake.sh` boot line to `insert_modules.sh` coexists cleanly with the Wi-Fi root hook, and `l05g_root.py uninstall` removes **only** `/data/ssh/start_ssh.sh` lines (preserving Hermes's lines).

### 8.3 Deploying Hermes and disabling stock Cast/Chrome 86 (`speaker/`)

Follow [`SPEAKER.md`](SPEAKER.md) and the README Quick Start (Step 2 onward):

```bash
# On your PC (with ARM cross toolchain installed):
bash speaker/build-armhf.sh
bash speaker/deploy.sh --host <SPEAKER_IP> --ssh-port 2222 --no-restart --dry-run   # preview first
bash speaker/deploy.sh --host <SPEAKER_IP> --ssh-port 2222 --no-restart
```

Then set `HERMES_SERVER_IP` and `/data/hermes/token` on the speaker, run `install-overlay.sh apply` on the speaker and reboot as documented in `SPEAKER.md`.

**Interaction with Wi-Fi root persistence — verified from installer source:**

- `speaker/install-overlay.sh` writes **only** `/usr/bin/hermes-noop_idle`, `/usr/bin/hermes-noop_exit0` (new overlay files), `/chrome/client_auth_indiv` (wrapper, after backing up stock to on-device `/chrome/client_auth_indiv.stock`), and RAM bind mounts via `stock-services.sh`. **It does not modify `/usr/bin/insert_modules.sh`.**
- Therefore your Wi-Fi root hook in `insert_modules.sh` keeps starting Dropbear on port `2222` on every boot — **root SSH keeps working after installing Hermes**.
- Once Hermes's overlay wrapper is active and you have rebooted, stock Cast services (`cast_receiver`, `iot_audio`) are stopped/masked and **TCP `8008`, `8009` and `8443` no longer listen** (measured on the project speaker — see [`SECURITY.md`](SECURITY.md) §6.3). That closes the Chromium 86 / Cast attack surface on your LAN — **and as a side effect it also means `l05g_root.py root` (which relies on stock Cast launching) cannot re-run while stock Cast is disabled.**
  - That is expected and fine: **SSH root on `2222` is independent of Cast and continues to work.**
  - Manage and roll back root SSH over SSH (`uninstall --yes` works while SSH is up). Only if you ever restore stock Cast services (e.g. `install-overlay.sh rollback` + reboot) would the Wi-Fi exploit path become reachable again.

---

## 9. How the exploit chain works (technical deep dive)

The entire chain runs over Wi-Fi/LAN against stock `1.52.272222` with `/system/build.prop` unchanged. Nothing is flashed to NAND; persistent changes are limited to UBIFS overlay upper layers (`/data/ssh` and one `insert_modules.sh` line) and transient staging in tmpfs.

### Stage A — Stock Cast app launch loads our JavaScript (`DashCast` URL loading)

- Stock `cast_shell` exposes unauthenticated Cast v2 app launching on TCP `8009` / receiver protocol (`8008` HTTP `eureka_info` provides `ssdp_udn` used to construct the `Chromecast` device info dynamically — no hardcoded device UUID in code).
- Using upstream `pychromecast` (`Chromecast` + `DashCastController` for `appId "84912283"`, namespace `urn:x-cast:com.madmod.dashcast`), the runner launches DashCast and passes `{"url": "http://<PC_IP>:<lab_port>/payload..."}`.
- **DashCast is not exploited:** it is a legitimate public Cast receiver whose sole designed feature is loading a user-supplied URL in a WebView/page. It ignores inline `<script>` in fetched HTML on this stack, so our page loads `<script src="/payload.js">` (or equivalent script inclusion generated by `runner.py`) from the local HTTP lab server on your PC.
- All Mojo interactions use only handles already present in the renderer's JavaScript (`window.__ulfList` URLLoaderFactory handles and handles created via legitimate Mojo JS bindings) and clean message-send loops. Never bind unknown interfaces by guessing names or handle `1` — `NotifyBadMessage` / `ReportNoBinderForInterface` would kill the renderer immediately. Mojo handle indices are never leaked by double `MojoGetMessageData` without draining; pointers with bit 31 set are handled unsigned in JS (`>>> 0`).

### Stage B — Renderer RCE: `CVE-2021-30599` (V8 TurboFan type confusion)

- Stock build runs `Chromium 86.0.4240.121` with V8 `8.6.395.52` (`M86-LTS` branch cut June 2021, never updated by Xiaomi OTA).
- The renderer payload uses the `CVE-2021-30599` TurboFan typer confusion trigger skeleton (`stage1` / `doArbRead` pattern in `l05g_root_lib/data/js_prelude.js`; attribution in `ATTRIBUTION.txt`) together with the `TypeGuard` / `ReduceArrayIteratorPrototypeNext` primitive to obtain:
  - arbitrary 32-bit read/write inside the renderer address space (`w32` / read primitives),
  - native ARM32 code execution in Wasm JIT RWX pages (custom C code in `csrc/ckit_v5.c` and `csrc/kit.S` cross-compiled offline to flat Thumb blob `px_code.bin` / `ckit_v5_kit.js` — raw position-independent Thumb machine code copied into executable memory, not an ELF loaded from disk).
- Inside the renderer, seccomp-bpf blocks direct `open`, `openat`, `execve`, `socket`, `connect` and `clone` (verified empirically — `uid=1000` `testTrap` reports seccomp trap `-38` / `ENOSYS`-style denial). So renderer RCE alone is not root. The renderer's job is to speak **Mojo IPC** to the unsandboxed browser/network process.

### Stage C — Measuring browser-process ASLR (`ebCS_B`) with `URLLoader` OOB without crashing

- A crucial empirical fact on L05G: **the browser/network process `cast_shell` base (`ebCS_B`) differs from the renderer's `ebCS` base** because renderer and browser are separate processes with independent ASLR (observed deltas of several MiB, e.g. renderer `0xaac1f000` vs browser `0xaaf9f000` — sample addresses only, randomized each run). Building fake browser vtables with the renderer's base causes an instant `SIGSEGV` on `T_net` at the first virtual call (`id()`).
- Instead, the renderer sends Mojo `URLLoader` requests (`do_ul_send` using raw `c_send_raw` and existing `window.__ulfList[idx]` handles — never binding `network.mojom.URLLoaderFactory` through foreign `InterfaceProvider` handles) with a `DataElement` of `type=6` (bytes) where `DE+72` `length` (e.g. `8192`) is honoured above the backing buffer's `bb_size` (e.g. `20` bytes). That is the `UL` out-of-bounds read primitive on this build.
- The POST bodies are sent **straight from the speaker's browser to our HTTP server on the PC** over TCP — we do not need to read Mojo response pipes back in the renderer (avoids handle leaks and pipe backpressure stalls).
- Each 8192-byte response body is scanned in Python for 32-bit words equal to `candidate_base + va` for a strict list of `cast_shell` vtable start virtual addresses (`l05g_root_lib/data/vt_strict.bin`, 25,501 u32 offsets derived from `R_ARM_RELATIVE` relocations of the local build's binary — a pure numeric offset table, not code). For each candidate page-aligned base, points are summed with a cap of 5 per distinct `va`. The true `ebCS_B` scores ~50–130 (typical observed 62–126) while random heap addresses around `0xd0...` score ~20–30.
- We require **two independent batches** to vote for the exact same base. With `ebCS_B` known exactly for the current browser process, fake vtables and ROP gadget addresses are valid in the browser process.

### Stage D — Browser UAF: `CVE-2021-38002` (`QuicTransport` / WebTransport UAF)

- The renderer opens a WebTransport session via `blink.mojom.QuicTransportConnector` (reached through the renderer's legitimate `BrowserInterfaceBroker` handle) to our local **`aioquic` 1.1.0** QUIC server (`QuicProtocolVersion.DRAFT_29`, ALPN `wq-vvv-01`, `max_datagram_frame_size=65536`, fresh self-signed P-256 certificate generated per state dir). This yields a valid `network.mojom.QuicTransport` handle `hQT`.
- Our server opens a **unidirectional incoming** stream (`is_unidirectional=True`, unicast `sid` such as `3`) and writes 16 bytes (`end_stream=False`). In `cast_shell`, this allocates a `QuicTransportStream` via `operator new(424)` → glibc `malloc(424)` → chunk size **`0x1b0`** (`request2size(424) = (424+11)&~7 = 432 = 0x1b0`), with pointer `B` inserted into `session->incoming_unidirectional_streams_` (circular buffer around `session+0x8b8..0x8c4`).
- After ~0.4 s the server calls `reset_stream(sid, 0)` and flushes (`transmit()`). Closed-stream cleanup on thread `T_net` calls `free(B)` (releasing the `0x1b0` chunk into tcache/LIFO bins) **while a stale pointer `B` remains in `incoming_unidirectional_streams_`** — `CVE-2021-38002`.
- We previously parked 76 `CreateStream` streams (`makeParks`) on `hQT` and drained their Mojo replies (`drain_qt_c`). After freeing `B`, we enable `no_ack` on the QUIC server (so `FreeMemSlices` on ACK does **not** free our sprayed slices) and write `76` messages of **exactly 424 bytes** (`WRSL:76`) containing our ROP payload. Mojo data pipe / message buffer allocation (`operator new`/`malloc` of 424 bytes on `T_net`) reclaims the freed chunk `B` via LIFO tcache.
- `GACC` (`nGuard=0`, `rid >= 9000`) invokes `gacc_beacon`: it calls `SendDatagram(DG_PRE)` (datagram order `ord=0` — arrives over the existing QUIC UDP socket even if `T_net` later parks in `sleep`), `AcceptUnidirectionalStream` (order `3`, which calls virtual `B->id()` on the reclaimed `B`), and `SendDatagram(DG_POST)`. Beacon receipts (plus HTTP `GET /helper.elf`) tell us over UDP/HTTP whether the fake vtable and ROP executed even if browser TCP later parks.

### Stage E — Address-agnostic ROP (`popen` without knowing heap address `B`)

When `OnIncoming` dispatches the first virtual method `B->id()`, register **`r0` already equals `B`** (`blx r1` at `cast_shell` offset `0x25332f4` on this build). The CPU works on the pointer value — we never need to know the numeric heap address `B` in our payload.

`runner.build_rop_payload(ebCS_B, cmd)` packs 424 bytes (unit-tested offline in `test_rop_payload_layout`):

| Offset in `B` | Content | Role |
|---|---|---|
| `+0x00` | `ebCS_B + 0x391e3ec` | Fake vptr: `[[B]+0x1c]` reads word at `ebCS_B + 0x391e408` = Thumb address `0x201aae5` of stack-pivot trampoline. |
| `+0x08` | `ebCS_B + 0x294da8f` | Target `[B+8]` for trampoline = gadget `G2` (`mov sp, r4 ; pop {r4, r5, r7, pc}`, Thumb offset `0x294da8e`). |
| `+0x0c` | `ebCS_B + 0xa6860b` | `pc` loaded by `G2` (`[B+0xc]`) = `G_A` (`add r0, sp, #0x90 ; pop.w {r3,r8,sb,sl,fp} ; pop {r4,r5,r6,r7,pc}`, offset `0xa6860a`). |
| `+0x10..0x30` | zeros (9 words) | Skipped by `G_A`'s two multi-register pops (`sp` lands at `B+0x38`). |
| `+0x34` | `ebCS_B + 0x89a691` | `pc` from `G_A` final `pop` = `POP_R1_PC` (`pop {r1, pc}`, offset `0x89a690`). |
| `+0x38` | `ebCS_B + 0x38cb70` | `r1` = pointer to static `"r\0"` string in `cast_shell` `.rodata` (`popen` mode `"r"`). |
| `+0x3c` | `ebCS_B + 0x16a4dbd` | `pc` = `popen` Thumb PLT/veneer (`0x16a4dbc`). |
| `+0x40` | `ebCS_B + 0x799115` | Return address for `popen` = `POP_R0_PC` (`pop {r0, pc}`, offset `0x799114`). |
| `+0x44` | `3600` | `r0` argument to `sleep` (seconds). |
| `+0x48` | `ebCS_B + 0x16b20e1` | `pc` = `sleep` Thumb veneer (`0x16b20e0`). |
| `+0xa0` | shell command + `NUL` | Command string: `r0` for `popen` comes from `G_A` computing `r0 = sp + 0x90` when `sp` was `B+0x10`, i.e. `B + 0xa0`. |

Execution flow:

1. `id()` dispatches into the Thumb trampoline (`0x201aae4`): it loads `[B+8]` into `r2`, sets `r4 = r0` (**`r4 = B`** — our buffer pointer saved in callee-saved `r4`), and branches `blx r2` into `G2`.
2. `G2` executes `mov sp, r4` → **`sp = B`** and pops `{r4, r5, r7, pc}` → `pc = [B+0xc]` = `G_A` with `sp = B+0x10`.
3. `G_A` computes `r0 = sp + 0x90 = B + 0xa0` (our command string), pops 10 words total (landing `sp` on `B+0x38`/`B+0x3c` so `POP_R1_PC` loads `r1 = "r"` from `B+0x38` and `pc = POPEN` from `B+0x3c`), and enters `popen`.
4. Because the command string sits at **`B + 0xa0` — above the stack pointer `sp`** — `popen`'s stack frames never overwrite the command string.
5. `popen` runs `/bin/sh -c "<cmd>"` in the **unsandboxed browser context (`uid=1000`, user `chrome`)**, returns to `POP_R0_PC` → `r0 = 3600` → `sleep(3600)`. Thread `T_net` sleeps at 0% CPU while the main browser thread stays alive (TCP `8008`/`8009` stay up). Even if a watchdog later restarts the browser, our Dropbear daemon is already reparented to PID `1` and survives.

The shell command (`< 263` bytes inside `B` — asserted by `build_rop_payload`) downloads `helper.elf` from the HTTP server on your PC (`curl` with `wget` fallback) into `/data/chrome/tmp/.hr`, makes it executable (`chmod 700`) and runs it.

### Stage F — From browser (`uid=1000`) to root (`uid=0`) via `/chrome/dumpstate` and `net_mgr`

`helper.elf` (freestanding static ARM ELF built from `csrc/helper.c` on your PC — no libc, direct syscalls) runs as `chrome` (`uid=1000`) and escalates to root using a local L05G privilege boundary (documented for defenders in `SECURITY.md`):

1. Creates symlink `/data/chrome/tmp/.ds<TS>.txt.tmp` → `/etc/dhcpcd/adjust_resolv_conf_priority` and `fork()`s a child that runs `execve("/chrome/dumpstate", ["dumpstate", "-o", "/data/chrome/tmp/.ds<TS>", "-w", w_arg], ...)` (option `w_arg` embedded in `helper.elf` at compile time via `helper_build.py`).
2. `dumpstate` writes its `-w` output (which begins with a newline, then a base64 `echo '<stage2_b64>' | base64 -d > /data/chrome/tmp/.s<TS>.sh && exec /bin/sh /data/chrome/tmp/.s<TS>.sh` bootstrap line, then `exit 0`) via the `.tmp` symlink and **renames it over the target**, replacing `/etc/dhcpcd/adjust_resolv_conf_priority` (owned by root escalation) with our bootstrap script.
3. The parent `helper` waits on its child with `wait4` (`sys4(114, pid, &st, WNOHANG, 0)` loop, exiting with `15` on timeout instead of racing a fixed `sleep 2`), polls the target script for a unique marker (`echo 'IyEvYmluL3No` — base64 of `#!/bin/sh`), cleans up the `.ds` artifacts, then connects to **`/dev/socket/net_mgr`** (`AF_UNIX` `SOCK_SEQPACKET`) and sends the 20-byte command `dns google_server 1\0` (holding the socket ~0.3 s, with bounded retries and stage2 completion verification). `net_mgr` executes `/etc/dhcpcd/adjust_resolv_conf_priority` **as `root` (`uid=0`)** with argument `true` — running our bootstrap as root.
4. Because bootstrap does `exec /bin/sh /data/chrome/tmp/.s<TS>.sh` from a **separate new inode file**, `stage2` can safely overwrite and restore `/etc/dhcpcd/adjust_resolv_conf_priority` in place while running without corrupting its own executing script.
5. `stage2` (`umask 077`):
   - generates the on-device ECDSA host key if missing (`sshd_keys -t ecdsa -f /data/ssh/dropbear_ecdsa_host_key -s 256`),
   - writes `/data/ssh/authorized_keys` and `/data/ssh/start_ssh.sh` (`-s`, `unset ANDROID_PROPERTY_WORKSPACE`, fd `3..9` closing, `/.ssh/authorized_keys` copy, `-R -r` host key on `-p <ssh_port>`),
   - restores `/etc/dhcpcd/adjust_resolv_conf_priority` byte-for-byte via `cat /system.ro/etc/dhcpcd/adjust_resolv_conf_priority > ...` (in-place `cat >` preserving inode), sets `chmod 0700` and `chown 1013:1013`, and runs it once with `true` to restore normal DNS resolver state (no nested `flock` on the same lock file),
   - removes the temporary `.ds` symlink/file artifacts,
   - saves `/data/ssh/insert_modules.sh.orig` on-device reference copy (using only built-in/basic tools) and idempotently appends the single hook line `sh /data/ssh/start_ssh.sh >> /data/ssh/dropbear.log 2>&1 &` to `insert_modules.sh` (checked with `grep -q "/data/ssh/start_ssh.sh"`),
   - stops any stale `sshd` on `-p <ssh_port>` from `net_mgr` context (not an SSH session, so it never kills its own channel) and starts `start_ssh.sh` fresh,
   - writes `ts` to `/data/ssh/.install_done` (only **after** starting the new daemon — so `.install_done` plus `uid=0` key login proves the new install finished),
   - removes itself (`rm -f /data/chrome/tmp/.s<TS>.sh`).

After `root_ssh_for_stage` confirms `uid=0` + matching `.install_done`, the PC tool also removes its `.hr`/`.ds` temp files (`clean_own_temp_files`) and runs full `verify`.

### Reproducibility of bundled payloads (`rebuild_data.py`)

`rebuild_data.py` rebuilds the six code-derived `data/` artifacts from our own C/ASM sources in `csrc/` using `arm-linux-gnueabihf-gcc` / `objcopy` / `readelf` / `nm` / `as` / `ld` (or `--cross-gcc <path>`):

- `px_code.bin` (4,800 B) and `px_offs.json` — flat Thumb renderer/payload code and symbol offsets, built from `csrc/payload_qt.c`
- `ul_code.bin` (416 B) and `ul_offs.json` — `UL` OOB Mojo sender Thumb blob and offsets, built from `csrc/ul_send.c`
- `ckit_v5_kit.js` (81,055 B) — generated JS kit, built from `csrc/ckit_v5.c` + `csrc/sys_arm.S` + `csrc/ckit.ld` (via `ckit_kit_gen.py`)
- `js_kit.js` (4,958 B) — generated JS assembly helper kit, built from `csrc/kit.S`

`python3 unlock/wifi/rebuild_data.py --check` (check mode is also the default without `--write`) compiles in an external `tempfile.TemporaryDirectory` **outside** the package and checks byte-for-byte `MATCH` against `data/` without modifying package files or leaving `.o`/ELF files behind. (`--write` regenerates them in place.)

The remaining `data/` files are `js_prelude.js` (static JS trigger source), `payload.js.tmpl` (our JS template text) and `vt_strict.bin` — a **pure numeric array of 25,501 little-endian `uint32` RVAs of vtable slots** (`102,004` bytes = `25,501 × 4`, values in code RVA range `0x36aa2a0..0x38ffd54`, **zero code bytes**). `vt_strict.bin` can be regenerated from a local `R_ARM_RELATIVE` relocation dictionary `rel_slots.pkl` extracted from your own `cast_shell` via `rebuild_data.py --rel-slots-pkl <path>` (the `rel_slots.pkl` cache itself is **not** bundled and not needed at runtime). **Zero ELF headers, zero vendor binaries/scripts, zero private keys exist anywhere in `unlock/wifi/`**.

---

## 10. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `preflight REFUSED: Unsupported cast_build_revision=...` | Your speaker runs a different Cast build than `1.52.272222`. Do **not** force it casually — ROP gadget offsets and `ebCS_B` vtable offsets are build-specific and will crash or fail. Use UART Method A/B in [`UNLOCKING.md`](UNLOCKING.md) instead. (`--allow-untested-build` exists for advanced research at your own risk.) |
| `preflight: failed to fetch http://<target>:8008/setup/eureka_info` | Wrong `--target-ip`, speaker offline or still booting, AP/client isolation, or stock Cast already masked by Hermes `install-overlay.sh`. If Hermes overlay already disabled stock Cast, you already have persistent root SSH on port `2222` — use SSH directly. |
| `root` runs 1–3 attempts, logs show browser disconnects / `8008` temporarily closed, then succeeds (or times out) | Expected natural UAF reclaim misses. Browser auto-restarts in seconds. Use default `--attempts 4` or pass `--attempts 8` and give it time. Check `logs/exploit_*.log` and `stats.jsonl` in `--state-dir` for per-attempt timings and `helper_rc`. |
| `helper.elf` fetched (`attempt_start_to_helper_fetch_seconds` present), but `root` reports `Root SSH ... not confirmed` | Look at `helper_rc` in `stats.jsonl`: `0` means helper finished cleanly (check device `/data/ssh/install-<ts>.log` and `/data/ssh/dropbear.log` once root is back); non-zero `helper_rc` indicates `fork` (`10`), `dumpstate` timeout (`11` / `15` path depending on stage), socket creation (`12`) or `net_mgr` connect (`13`) issue. Also check `net_mgr` lock health: orphan daemons from *other* tools holding `/tmp/resolv.conf.lock` block `net_mgr`'s `flock` — our `start_ssh.sh` closes fds `3..9` specifically so **our** Dropbear never does this. A clean OS reboot (`sync; /system/bin/reboot` via working root SSH, or physical power-cycle of your speaker only if SSH is unavailable) clears `/tmp` lock holders without touching `/data` Wi-Fi config. |
| `Permission denied (publickey)` on port `2222` | You passed a different `--key`/`--state-dir` than the install used, an old orphan `sshd` from an interrupted experiment still holds `2222` with an old `authorized_keys`, or you are using an Ed25519 key (`unknown algo` in Dropbear). Run `l05g_root.py root --target-ip <SPEAKER_IP> --state-dir <original_state>` (or with default state) — `stage2` replaces stale listeners and writes fresh `authorized_keys`. Check `/data/ssh/dropbear.log` via `shell -- cat /data/ssh/dropbear.log`. |
| `none` auth succeeds / `verify OVERALL: False` because `none` is not rejected | Should never happen with this tool (it always writes `-s` and never `-B`). Verify `/data/ssh/start_ssh.sh` on speaker and ensure an *older* `sshd` from another tutorial (started with `-B`) is not what answered your probe. Kill stale `sshd` via `root` reinstall or rollback and re-verify. |
| SSH connects but `/.ssh/authorized_keys` seems missing after reboot | By design `/` is ramfs. `start_ssh.sh` recreates `/.ssh` from `/data/ssh/authorized_keys` on every boot. If `/data/ssh` is missing, someone ran `uninstall` or factory-reset the device (never factory-reset). |
| `Error: arm-linux-gnueabihf-gcc not found` | Install `sudo apt-get install gcc-arm-linux-gnueabihf` or pass `--cross-gcc /path/to/arm-linux-gnueabihf-gcc`. |
| `aioquic 1.1.0 (DRAFT_29) not available` or `pychromecast not available` | You ran with system Python instead of `.venv-wifi` after `pip install -r unlock/wifi/requirements.txt`. Activate the venv or call `/path/to/.venv-wifi/bin/python unlock/wifi/l05g_root.py ...` directly. |
| `Dropbear` log says `disabled on stable-channel` | Means something started `/system/usr/bin/sshd` directly **without** `start_ssh.sh` and its `unset ANDROID_PROPERTY_WORKSPACE`. Always start via `sh /data/ssh/start_ssh.sh` (or use `harden_ssh.sh` which also includes `unset ANDROID_PROPERTY_WORKSPACE`). Never edit `build.prop` on flash for this. |
| Port conflicts with local services on your PC | Default `--quic-port 0 --http-port 0 --lab-port 0` already auto-picks free ports. If you overrode them with fixed ports, pick other free ports. |

---

## 11. Licenses, CVE credits and third-party components

- **Our unlock code in `unlock/wifi/`** (`l05g_root.py`, `l05g_root_lib/*.py`, `csrc/*`, `rebuild_data.py`, `tests/`, our JS/ROP/glue code except the specific adapted trigger pattern noted below) is **original work for this project, released under the MIT license** (`LICENSE`).
- **MIT attribution — `anvbis/chrome_v8_ndays`:** the V8 `CVE-2021-30599` type-confusion trigger skeleton pattern in `l05g_root_lib/data/js_prelude.js` (`stage1` / `doArbRead` pattern) is adapted from the reference PoC pattern published in <https://github.com/anvbis/chrome_v8_ndays> (**MIT License**, `Copyright (c) 2022 Anvbis`). The full MIT license text and copyright notice are included verbatim in [`../unlock/wifi/ATTRIBUTION.txt`](../unlock/wifi/ATTRIBUTION.txt). Original vulnerability report: **`CVE-2021-30599`**, Chromium bug **`1234770`** (<https://crbug.com/1234770>), reported by **Manfred Paul** (2021-07-30).
- **Browser UAF — `CVE-2021-38002`:** Use after free in Web Transport (`QuicTransport` UAF), Chromium bug **`1260940`** (<https://crbug.com/1260940>), reported by **`@__R0ng` of 360 Alpha Lab** (2021-10-28). The `QuicTransport` UAF exploitation, `UL` OOB `ebCS_B` leak scoring, ROP layout, Mojo plumbing, C helpers and stage scripts in this repository are original code written for this project (no public PoC repository for `CVE-2021-38002` was copied).
- **DashCast (third-party Cast receiver app):** `appId "84912283"`, namespace `urn:x-cast:com.madmod.dashcast` — public third-party Google Cast receiver app by its developer **MadMod**, launched through upstream `pychromecast.controllers.dashcast.DashCastController` strictly for its intended function (loading a URL). DashCast itself is **not exploited** and **no DashCast code or assets are bundled** in this repository.
- **Background research reading only — NO code used from these sources** (abandoned research vectors, credited for completeness):
  - `GHSL-2021-124` / **`CVE-2021-30528`** (Use after free in WebAuthentication), Chromium bug **`1206329`**, reported by **Man Yue Mo of GitHub Security Lab** (<https://securitylab.github.com/advisories/GHSL-2021-124-chrome/>, repository <https://github.com/github/securitylab>, **MIT**). **No code used.**
  - **`CVE-2021-30633`** (IndexedDB UAF), Chromium bug **`1247766`** (<https://github.com/RICSecLab/exploit-poc-public>, directory `CVE-2021-30633`, **Apache-2.0**). Abandoned vector — **no code used**.
- **Runtime dependencies installed via `pip` (none vendored or bundled in this git repository):** `aioquic` (**BSD-3-Clause**, with `pylsqpack` **BSD-3-Clause** + `ls-qpack` **MIT**, `cryptography` **Apache-2.0 OR BSD-3-Clause**, `pyOpenSSL` **Apache-2.0**, `service-identity` **MIT**, `certifi` **MPL-2.0**), `pychromecast` (**MIT**, with `casttube` **MIT**, `zeroconf` **LGPL-2.1-or-later** — external unmodified pip library on your PC, `protobuf` **BSD-3-Clause**, `requests` **Apache-2.0**, `urllib3`/`idna`/`ifaddr`/`attrs` etc. under their respective licenses), and `esprima` (**BSD-2-Clause**, `Copyright JS Foundation and other contributors, https://js.foundation/`). Because pip installs these packages unmodified on the user's machine, their licenses (including LGPL-2.1-or-later for `zeroconf`) apply to those external libraries in the user's environment and do not relicense our MIT source code. Full details in [`../THIRD_PARTY.md`](../THIRD_PARTY.md).
- **Optional external tools not in git:** OpenSSH `ssh`/`ssh-keygen` (BSD-style licenses) and `arm-linux-gnueabihf-gcc` (GCC **GPL-3.0 with GCC Runtime Library Exception** — used strictly as an external compiler to build our freestanding `-nostdlib` helper from our own C source; a compiler's license does not apply to the compiled output). Optional Python `unicorn` (**GPL-2.0** upstream `COPYING` despite wheel metadata) is never installed by default and skipped when absent.

---

## Further reading

- UART / U-Boot ramfs / `/system` overlay unlock and raw NAND backups: [`UNLOCKING.md`](UNLOCKING.md)
- Stock Chromium 86 attack surface and hardening checklist: [`SECURITY.md`](SECURITY.md)
- Speaker software build, deploy, stock service masking and rollback: [`SPEAKER.md`](SPEAKER.md) and [`../speaker/README.md`](../speaker/README.md)
- Unlock tool directory summary: [`../unlock/README.md`](../unlock/README.md)
