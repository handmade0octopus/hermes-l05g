# Speaker-side software reference (Xiaomi L05G)

This document describes the software that runs **on the Xiaomi Smart Speaker IR Control L05G**
itself: process layout, how stock Xiaomi mic/audio services are shadowed without flashing,
filesystem/overlay persistence, network and local protocols, volume control and local auto-volume,
chimes, logs, debugging, cross-compilation and deployment.

Related documentation:
- [DISPLAY-AND-BUTTONS.md](DISPLAY-AND-BUTTONS.md) — top RGB LED, 4-digit IS31FL3236 display, stock display IPC, evdev buttons and mute guard.
- [ARCHITECTURE.md](ARCHITECTURE.md) — end-to-end system architecture.
- [UNLOCKING.md](UNLOCKING.md) — obtaining root via UART/overlay, SSH on port 2222 and system overlay setup.
- [UNLOCKING-WIFI.md](UNLOCKING-WIFI.md) — Wi-Fi-only software root without opening the case (build `1.52.272222`); its `insert_modules.sh` SSH hook is untouched by `install-overlay.sh` and keeps root SSH on `2222` alive after stock Cast is masked.
- [SERVER.md](SERVER.md) — server-side audio bridge, KWS, ASR, LLM gateway and TTS.
- [MUSIC-AND-VOLUME.md](MUSIC-AND-VOLUME.md) — separate music vs voice volume arbitration (`MUSIC`/`VOICE`/`IDLE`), local `music-*.sh` scripts and `music_server.py` music API/streaming.
- [WAKE-WORDS.md](WAKE-WORDS.md) — wake-word models and training data.

---

## 1. Hardware and role in the system

| Property | Value |
|---|---|
| Device | Xiaomi Smart Speaker IR Control **L05G** (PCB family `AS05x`, this model `AS05G`) |
| SoC / RAM | Amlogic `A113X` / `AXG` family (ARM Cortex-A53, ARMv7/armhf userspace), 512 MiB RAM |
| Storage | 2 MiB bootloader NAND + 256 MiB system NAND (UBIFS on `/data`, squashfs on flash, UBIFS-backed overlays in `/cache`) |
| Userspace | Android-derived `init` (`init.rc` from boot ramdisk), bionic system libraries, BusyBox applets, `glibc` bridge components, Dropbear SSH |
| Microphones | Two PDM MEMS microphones `MIC1`/`MIC2` soldered on the mainboard, captured as stereo `ch0`/`ch1` on `hw:0,3` (16 kHz `S32_LE`) |
| Speaker | Driven through ALSA playback PCM `hw:0,2` (48 kHz `S16_LE` stereo) and TAS5805 amplifier (`/dev/i2c-0`, slave `0x2c`) |
| Display / LED | 4-character 7-segment display (`IS31FL3236A` at I2C `0x3c` on `/dev/i2c-1`, device node `/dev/isl32360`, module `R0102` on connector `J5`), top RGB indicator LED via `/sys/class/leds/{red,green,blue}/brightness` |
| Role | Thin audio client: captures mic PCM, streams it to the PC/server bridge, runs wake-loop TCP control commands, plays returned TTS WAVs and chimes, handles local buttons/volume/clock/mute. ASR, KWS, LLM and TTS run on the server (see [SERVER.md](SERVER.md)). |

### Microphone channel facts (important)

- The two captured PDM channels `ch0` and `ch1` are **not phase-aligned**; never average stereo to mono. Raw stereo `S32_LE` is forwarded to the server; the server divides `int32` samples by `65536.0`, clips to `S16_LE` mono and selects one channel.
- Walk-around testing on this hardware found **channel 0** (`ch0`) to be recognized better for wake word even where its RMS was similar to or lower than channel 1. Production uses `HERMES_MIC_CHANNEL="0"`.
- One stereo sample frame at 16 kHz `S32_LE` is **8 bytes** (`int32` ch0, then `int32` ch1). A 0.2 s analysis frame is `16000 * 0.2 = 3200` stereo rows = `25600` bytes.
- `pdm gain` is **shared** by both PDM channels; there are no per-channel gain controls. Default is `8` (`Audio In Source` = `VAD`). Do not raise gain solely because RMS looks low.

---

## 2. Runtime processes and responsibilities

Normal runtime (`start-wake.sh`) brings up these processes on the speaker:

| Process | Source script / binary | Responsibility |
|---|---|---|
| Control daemon | `hermes-control-armhf --daemon` (from `src/hermes-control-daemon.cpp`), started/supervised by `hermes-control-daemon.sh` | Single-threaded event loop owning physical input devices (`/dev/input/event0`, `/dev/input/event2`), mic mute state (`mic-muted`), `stream-mic.sh` start/stop, TAS5805 volume register, IS31FL3236 display I2C + stock `time_show` IPC state machine, and the local `AF_UNIX` command socket `/tmp/hermes-control.sock`. Handles `SIGTERM`/`SIGINT` cleanly (exits loop, closes fds, unlinks socket). |
| Night gate supervisor | `night-guard.sh daemon` (started by `night-guard.sh ensure-daemons`) | Every 5 s evaluates `allowed()`. Default config `HERMES_NIGHT_MODE="off"` makes `allowed()` always succeed, so the gate never closes in default production behavior. With `schedule` mode, acts only on **state transitions** (opens gate via `start-wake.sh` if stream not running; closes gate via `stop-wake.sh`, kills `aplay`, turns LED off, restores `CLOCK` on close). |
| TCP control loop | `control-loop.sh` → `/sbin/busybox nc -l -p $HERMES_CONTROL_PORT -e $BASE/control-command.sh` | Listens on speaker TCP port `8767` (configurable via `HERMES_CONTROL_PORT`). Serves one connection per `nc` invocation, then loops immediately. Overwrites `/tmp/hermes-control-error.log` on every attempt and sleeps 1 s only when `nc` exited non-zero **and** the error file is non-empty (prevents log spam if port is already bound). |
| TCP command handler | `control-command.sh` (executed by `nc -e`) | Authenticates `<TOKEN>` against `HERMES_TOKEN_FILE`, executes state/chime/mute/volume/display commands, and runs `PLAY`/`STATUS` playback asynchronously in background subshells. |
| Microphone stream | `stream-mic.sh` | Outer reconnect loop (`while true; ... sleep 1`): starts a subshell that writes `<token>` + newline to `nc` first, then runs `arecord -q -D <capture> -f S32_LE -r 16000 -c 2 -t raw` piped through `auto-volume-local-armhf` (if executable) into `/sbin/busybox nc <server-ip> <pcm-port>` (default `8766`). |
| Local auto-volume | `auto-volume-local-armhf` (from `src/auto-volume-local.cpp`) | Inline byte pass-through filter inside `stream-mic.sh` pipeline; forwards PCM unchanged and computes background noise frames locally (section 8). |

### Start order in `start-wake.sh` (why order matters)

1. `night-guard.sh ensure-daemons` → ensures `hermes-control-daemon.sh ensure` has started the C++ daemon and starts the `night-guard.sh daemon` loop if not already running.
2. `prepare-audio.sh` → stops stock mic/audio `init` services via `setprop ctl.stop`, ensures `time_show` is running, applies RAM bind masks, sets `SPK unmute` on, restores saved volume via daemon, sets `Audio In Source` `VAD` and `pdm gain`. **This runs before the night-gate check** so stock services never retain PCM ownership even if the night gate exits early.
3. `hermes-control-armhf DISPLAY CLOCK` → requests clock display (non-fatal if it fails).
4. If `night-guard.sh allowed` fails → runs `stop-wake.sh` and exits 0.
5. Otherwise: LED off, `stop-wake.sh` (clears any stale loops/orphaned `nc`/`arecord` first — makes `start-wake.sh` idempotent), start `control-loop.sh` in background and write `control.pid`, then either start `stream-mic.sh` (writing `stream.pid`) or, if `mic-muted` exists, set orange LED.

`stop-wake.sh` stops **only** streaming and TCP control (`control-loop.sh`, `stream-mic.sh`, `auto-volume-local-armhf`, the `nc` listener for `control-command.sh`, stream `nc` to server PCM port, `arecord`, and any remaining owner PID of capture PCM `/proc/asound/card0/pcm3c/sub0/status`). It deliberately leaves `hermes-control-armhf --daemon` running so physical buttons, mute indicator, volume buttons and clock continue working.

---

## 3. Shadowing stock Xiaomi services without flashing

### 3.1 Which stock services are shadowed vs left running

| Stock component | Init service name | Binary path | Treatment | Why |
|---|---|---|---|---|
| Stock mute monitor | `mute_service` | `/bin/mute_service` (`/system/bin/mute_service`) | `setprop ctl.stop mute_service` + bind-mounted to `hermes-noop_idle` | Non-`oneshot` service; grabs `pcmC0D3c` (`hw:0,3`) and speaks "the mic is muted" / "the mic's back on". |
| Stock voice input handler | `input_service` | `/bin/input_service` (`/system/bin/input_service`) | `setprop ctl.stop input_service` + bind-mounted to `hermes-noop_idle` | Non-`oneshot` service; reacts to buttons with spoken stock prompts and competes for audio. Masking it does **not** block kernel `evdev` events, which our C++ daemon reads directly from `/dev/input/event0` and `/dev/input/event2`. |
| Stock IoT audio capture | `iot_audio` | `/chrome/bin/iot_audio_capture` | `setprop ctl.stop iot_audio` + bind-mounted to `hermes-noop_exit0` | `oneshot` service; exiting `0` leaves it `stopped` permanently. Prevents `iot_audio_capture` children from starting. |
| Cast receiver entry | `cast_receiver` | `/chrome/cast_cli` | `setprop ctl.stop cast_receiver` + bind-mounted to `hermes-noop_exit0` | `oneshot` service; exiting `0` prevents `process_manager`, `cast_shell`, `update_engine` and `crash_uploader` from spawning. |
| Stock clock display | `time_show` | stock | **Left running** (started if not running in `prepare-audio.sh`) | Owns stock clock rendering and serves AF_UNIX socket `/tmp/12778` for clock IPC (state `2→3→6` unlock, `1` pause, `0x2b` brightness). |
| Top panel service | `panel_service` | stock | **Left running** | Kept active per board bring-up; buttons are read by our daemon from kernel `/dev/input/event*` nodes. |
| SSH daemon | Dropbear `sshd` | `/system/usr/bin/sshd` | **Left running** (started by unlock hook `/data/ssh/start_ssh.sh` on port 2222) | Management access for scripts and `deploy.sh`. See [UNLOCKING.md](UNLOCKING.md). |

### 3.2 Why not `kill -9` and why not edit `/init.rc`

- `mute_service` and `input_service` are non-`oneshot` `class service` entries in `/init.rc`. If you `kill -9` them, Android `init` **immediately respawns** them; they re-open `pcmC0D3c` and `arecord` fails with `Device or resource busy`. To stop a running instance use `setprop ctl.stop <service>` (property `ctl.stop`, value `<service>`) — never a background `kill -9` loop against a service that `init` keeps respawning.
- `/init.rc` lives inside the ramdisk of the boot partition (`mtd3`) and is unpacked into RAM at every boot. Editing the ramfs copy is lost on reboot. Stock `/init` supports only `start`/`stop`/`restart` control messages (`handle_control_message` has no `ctl.disable` action), and services without `oneshot` are restarted when their process exits. Adding `disabled` permanently would require flashing `boot`, which this project never does.
- A non-`oneshot` service whose binary is replaced by a process that **never exits and opens no devices** keeps `init.svc.<name>` in a clean `running` state with **zero restarts** and **0% CPU**. That is exactly `hermes-noop_idle` (`pause()` loop ignoring `SIGTERM`/`SIGHUP`/`SIGINT`; `SIGKILL` still terminates it).
- A `oneshot` service whose binary exits `0` immediately is marked `stopped` by `init` and is **never** respawned. That is `hermes-noop_exit0` (`return 0`).
- Because `/chrome/cast_cli` and `/chrome/bin/iot_audio_capture` exit `0` via `hermes-noop_exit0`, the Cast process tree never starts. On stock boot this tree was responsible for a severe ~60 s boot-reset loop observed on this hardware: `process_manager` relaunched `update_engine` every ~3 s, `update_engine` ran full OTA package verification (`PostInstall(): Verified: ...`) causing heavy CPU/flash I/O, which starved `/bin/watchdog -F` (9 s health-check timeout) or timed out Cast health checks, resetting uptime roughly every 60 s. Masking the two `oneshot` entry binaries eliminated that failure mode permanently without touching OTA partitions.

### 3.3 Stub locations, permissions and ownership

Stubs are **our own MIT-licensed C code** built from `speaker/src/noop_idle.c` and `speaker/src/noop_exit0.c` — never stock binaries.

- Installed at `/usr/bin/hermes-noop_idle` and `/usr/bin/hermes-noop_exit0`. On this device `/usr/bin` maps into `/system/usr/bin` on the persistent `/system` overlay (`upperdir=/cache/.system.overlay`, so files persist at `/cache/.system.overlay/usr/bin/...`).
- Must be mode **`0755` owned by `root:root`** so non-root service users (such as `chrome`) can execute them.
- Bind-mount sources are placed on `/system` overlay (rather than only `/data/hermes`) so they exist early in `init` even before `/data` timing and survive reboots. `deploy.sh` installs copies in `/data/hermes/` **and** atomically installs them into `/usr/bin/` via temp-file + `mv` (atomic rename avoids `ETXTBSY` when replacing a stub that is already `pause()`ing).

### 3.4 RAM bind mounts and `/proc/mounts` idempotency

- `mount -o bind <stub> <target>` only alters the **in-memory mount table** of the current mount namespace. It works even while `/` is still mounted read-only (before `/init.rc` remounts `/` `rw` around line 258) and never writes to the squashfs or UBIFS blocks holding the target binary.
- `/bin` is a **symlink to `/system/bin`**. After binding over `/bin/mute_service`, `/proc/mounts` records the resolved mountpoint `/system/bin/mute_service`. Both `stock-services.sh` and `client-auth-indiv-wrapper.sh` account for this (`/bin/...` checked as `/system/bin/...`) so repeated runs never stack duplicate bind mounts.
- Both scripts compare `/proc/mounts` field 2 with shell builtins (`while read -r _dev mnt _rest`) rather than fuzzy string matching. `stock-services.sh` also verifies each stub exists and is executable before binding.
- Bind mounts are RAM-only: they disappear on reboot and must be re-applied either by the early boot hook below or by `stock-services.sh apply` (`prepare-audio.sh` runs `stock-services.sh apply` on every start).

### 3.5 Early-boot hook `/chrome/client_auth_indiv`

Stock `/init.rc` runs an `exec` of `/chrome/client_auth_indiv` (observed at line 248: `--action=ensure --logtofile`) **two commands before `start mute_service`** (observed at line 250), and `/chrome` is an `overlayfs` mounted early in `on fs` (lines 74–76) with persistent `upperdir=/cache/.chrome.overlay`. This gives a flash-free hook that executes in the correct order before any stock mic/audio service starts:

1. Stock `init` executes `/chrome/client_auth_indiv` → hits our text shell script on the `/chrome` overlay upper layer (lower squashfs layer untouched).
2. Our wrapper (`speaker/client-auth-indiv-wrapper.sh`) performs the four idempotent RAM bind mounts using only shell builtins and `/bin/mount` (works while `/` is `ro`, does not depend on `/data`).
3. The wrapper finishes with `exec /chrome/client_auth_indiv.stock "$@"` (passing through `--action=ensure --logtofile`), so the original stock auth logic still runs normally on the device (`rc=0`) and stock boot behavior other than the four masked binaries is unchanged.
4. Later, `start mute_service` / `start input_service` exec our `hermes-noop_idle` stub → state `running`, no PCM opened, no voice prompt, no respawn loop. `start iot_audio` / `start cast_receiver` exec `hermes-noop_exit0` → exit `0` → state `stopped` permanently, no Cast/IoT daemons.

**Installing the persistent hook** (run as root on the speaker after `deploy.sh`):

```sh
# Review status first:
sh /data/hermes/install-overlay.sh status
# Install stubs (0755 root:root) and wrapper (0700 root:root), backing up original hook once:
sh /data/hermes/install-overlay.sh apply
# Reboot once so Android init starts all services cleanly against the bind-mounted stubs:
reboot
```

`install-overlay.sh apply` is strictly idempotent and safe on re-run:
- Installs stubs via temporary copy + `chmod 0755` + `chown 0:0` + atomic `mv`.
- Backs up `/chrome/client_auth_indiv` to `/chrome/client_auth_indiv.stock` (`0700`, `root:root`) **only once** — it **never** overwrites an existing `.stock` backup.
- Refuses to proceed (exit 1) if `/chrome/client_auth_indiv` is already the Hermes wrapper (detected by marker comment) but `.stock` is missing or empty, or if `.stock` is missing and the target does not exist.
- Writes the wrapper atomically to `/chrome/client_auth_indiv` (`0700`) and calls `stock-services.sh apply` for immediate effect in the current boot as well.

**Never publish `.stock`:** `/chrome/client_auth_indiv.stock` is a proprietary Xiaomi stock file that stays **only on the speaker** in `/chrome` (upper layer `/cache/.chrome.overlay`). Never download it to a PC into this repository, commit it, or include it in support bundles. Never delete `.stock` on a device you intend to roll back.

**Rollback to 100% stock behavior** (no flashing required):

```sh
sh /data/hermes/install-overlay.sh rollback
# Verify and reboot to let init re-evaluate services cleanly:
reboot
```

`rollback` refuses to run if `.stock` is missing/empty, restores `/chrome/client_auth_indiv` from `.stock` via atomic `mv` (leaves `.stock` itself on the device for safety), unmounts the four RAM bind mounts (`umount /system/bin/mute_service`, `/system/bin/input_service`, `/chrome/bin/iot_audio_capture`, `/chrome/cast_cli`), and prints instructions to reboot. To also remove files completely from the overlay upper layers (advanced manual step), one can remove `/cache/.chrome.overlay/client_auth_indiv` (revealing the untouched lower-layer original) and the two stub upper files under `/cache/.system.overlay/usr/bin/` — do not touch `/data` token/config unless intended.

`stock-services.sh` itself provides only `apply` and `status` (no background guard/killer loop). Example `status` output:

```text
/bin/mute_service masked=1
/bin/input_service masked=1
/chrome/bin/iot_audio_capture masked=1
/chrome/cast_cli masked=1
mute_service=running
input_service=running
iot_audio=stopped
cast_receiver=stopped
```

Here `mute_service=running` and `input_service=running` refer to our `hermes-noop_idle` stubs (`init` sees them running); `masked=1` proves the binary path is bind-mounted to our stub.

### 3.6 Persistence summary

| Storage area | Backing store | Survives reboot? | What Hermes stores there |
|---|---|---|---|
| `/data/hermes`, `/data/ssh` | UBIFS on NAND (`/data` partition) | Yes | Scripts, binaries, config, token (on device), chimes, saved volume/mute state, wake enrollment recordings, SSH keys/config. |
| `/system` upper layer (`/usr/bin/...`, `/usr/bin/insert_modules.sh`, `/system/build.prop` overrides) | `/cache/.system.overlay` (UBIFS) | Yes | `hermes-noop_idle`, `hermes-noop_exit0`, boot hook `insert_modules.sh` (SSH + `start-wake.sh`). |
| `/chrome` upper layer (`/chrome/client_auth_indiv`) | `/cache/.chrome.overlay` (UBIFS) | Yes | `client-auth-indiv-wrapper.sh` as `/chrome/client_auth_indiv` and on-device `.stock` backup. |
| `/` rootfs, `/init.rc` | RAMFS unpacked from `boot` ramdisk | No | Nothing persistent (edits vanish on reboot). |
| Bind mounts (`mount -o bind`) | Mount table in kernel RAM | No | Re-applied at boot by `/chrome` hook and at runtime by `prepare-audio.sh` → `stock-services.sh apply`. |
| `/tmp` | tmpfs | No | Unix socket, display state, auto-volume target, pid files, logs (32–64 MB scale — keep files small!). |

Boot-time launch of SSH and `start-wake.sh` is wired via `/usr/bin/insert_modules.sh` (a shell hook on the `/system` overlay that stock init already runs for module insertion, also used by the rooting/SSH setup — see [UNLOCKING.md](UNLOCKING.md)). It runs `/data/ssh/start_ssh.sh` and `/data/hermes/start-wake.sh` (both detached/backgrounded so they do not block module init). Credit for related public rooting approaches as prior art/references (scripts here are original clean implementations): `duhow/xiaoai-patch` (GPL-3.0), `sh4tteredd/xiaoai-patch` (GPL-3.0), `cotofledo/l09g-cortana` (MIT).

---

## 4. Files and directories on the speaker

### `/data/hermes/` (persistent)

| Path | Purpose |
|---|---|
| `hermes-speaker.conf` | Active shell-sourced configuration (created by `deploy.sh` from `.example` **only if missing**, mode `0600`). Override path with `HERMES_CONF`. |
| `hermes-speaker.conf.example` | Reference configuration installed alongside the active config. |
| `hermes-env.sh` | Sourced loader that reads `hermes-speaker.conf` and applies defaults + exports (used by all runtime scripts). |
| `token` | Shared secret token (single line). **Never** created or overwritten by `deploy.sh`; keep `chmod 600`. Must equal the server bridge's token. |
| `hermes-control-armhf` | Static ARM C++ daemon binary and CLI client (`--daemon` runs server mode; any args run client mode). |
| `auto-volume-local-armhf` | Static ARM C++ inline auto-volume filter. |
| `display-segments-armhf` | Direct IS31FL3236 segment/PWM writer (`/dev/i2c-1`, `0x3c`). |
| `input-key-listener-armhf` | Standalone fallback evdev listener (not run alongside the daemon). |
| `input-event-logger-armhf` | Diagnostic logger polling `event0`..`event4` (ARM 32-bit only). |
| `stock-display-net-armhf`, `stock-display-ipc-armhf` | Stock `/tmp/12778` IPC clients used by the C++ daemon (and manual display tests). |
| `display-write4-armhf` | Stock `/dev/isl32360` 4-digit ioctl writer (diagnostic/fallback). |
| `is31fl3236-dump-armhf` | Read-only IS31FL3236 register dump `0x00..0x4f`. |
| `hermes-noop_idle`, `hermes-noop_exit0` | Built no-op stubs (also installed into `/usr/bin/`). |
| `*.sh` | Runtime scripts (`start-wake.sh`, `stop-wake.sh`, `control-loop.sh`, `control-command.sh`, `stream-mic.sh`, `prepare-audio.sh`, `night-guard.sh`, `hermes-control-daemon.sh`, `led.sh`, `stock-services.sh`, wrappers `mute-guard.sh`, `volume-guard.sh`, `display-control.sh`, manual helpers `ask-hermes.sh`, `record-wake-samples.sh`, `record-walkaround-30s.sh`, fallback `display-loop.sh`, overlay installer `install-overlay.sh`). Mode `0700` after `deploy.sh`. |
| `client-auth-indiv-wrapper.sh` | Source copy of the `/chrome` wrapper (installed to `/chrome` by `install-overlay.sh`, not run from `/data`). |
| `chime-accepted.wav`, `chime-armed.wav`, `chime-followup.wav`, `chime-timeout.wav`, `chime-session.wav` | Notification chimes (48 kHz stereo S16 PCM). |
| `volume-state` | Current volume mode written atomically by daemon: literal `AUTO` or decimal integer `0..100`. |
| `manual-volume` | Last user-chosen manual volume (`0..100`, snapped to 10). **Never** overwritten by auto-volume. |
| `mic-muted` | Presence flag (content `1`, mode `0600`) meaning microphone is muted. Deleting it via API (`MUTE SET 0`) un-mutes. |
| `night-until` | Unix timestamp until which a night-gate exception is granted (only consulted when `HERMES_NIGHT_MODE=schedule`). |
| `auto-volume-config` | Optional live calibration override for auto-volume (`min max floor_db ceil_db`, section 8.5). |
| `control.pid`, `stream.pid`, `hermes-control-daemon.pid`, `night-schedule.pid` | PID files. Scripts always cross-check `/proc/<pid>/cmdline` before signaling a PID (PID-reuse safety). |
| `wake-enrollment/<label>/` | Labelled short stereo WAV recordings created by `record-wake-samples.sh`. |
| `walkaround-<label>.wav` | 30 s walk-around recordings created by `record-walkaround-30s.sh`. |
| `.bak-<timestamp>/` | Backups of **only the files replaced** by a deploy (created on demand). Never contains `token`, config or recordings. |

`deploy.sh` never touches `token` (except tightening its mode to `0600` if present), `mic-muted`, `volume-state`, `manual-volume`, `night-until`, `hermes-speaker.conf` (if present), or recording directories.

### `/tmp/` (tmpfs, volatile)

| Path | Purpose |
|---|---|
| `/tmp/hermes-control.sock` | Local `AF_UNIX` socket (`0600`) for `hermes-control-armhf` client ↔ daemon. |
| `/tmp/12778` | Stock `time_show` `AF_UNIX` socket used by stock display IPC. |
| `/tmp/hermes-display-state` | State marker read by auto-volume and tools (`CLOCK 0`, `ARMED <epoch>`, `BUSY <epoch>`, `PLAY <epoch>`, `VOLUME <text> <expiry>`, `TEXT <text> <expiry>`, `RAW <expiry>`). |
| `/tmp/hermes-auto-volume-target` | Current auto-volume target (multiple of 10; tmpfs). |
| `/tmp/hermes-control-error.log` | Last `nc -l` stderr (overwritten per loop iteration). |
| `/tmp/hermes-play.log` | Output of last `PLAY`/`STATUS` background worker. |
| `/tmp/hermes-play-worker.pid`, `/tmp/hermes-aplay.pid` | PID tracking for interrupting previous playback safely. |
| `/tmp/hermes-reply.XXXXXX` | Temporary downloaded WAV (created with `mktemp`, removed on completion/failure). |
| `/tmp/hermes-control-daemon.log`, `/tmp/hermes-display-ipc.log`, `/tmp/hermes-night-guard.log`, `/tmp/hermes-stream.log` | Daemon, display IPC, night gate and stream logs. |

> **tmpfs hygiene warning:** `/tmp` is only tens of MiB. Historically an orphaned `nc -l` holding port 8767 caused a retry loop to append over a million `nc: bind: Address already in use` lines (~33 MB) into an inherited night-guard log, filling `/tmp` to 100% and breaking socket binds/logging. Current mitigations: `control-loop.sh` writes with `>` (truncate) to a dedicated small `hermes-control-error.log`, `stop-wake.sh` kills orphaned `nc` listener processes by exact `cmdline` match, and the C++ daemon kills whole stream process groups. Never run two `control-loop.sh` instances concurrently.

---

## 5. Network ports and configuration

| Port / socket | Direction | Owner on speaker | Purpose | Auth |
|---|---|---|---|---|
| `8765` TCP (server) | Speaker → Server HTTP | Server bridge | Result WAV download `GET /v1/audio/result/<id>`, manual query `POST /v1/audio/query`, health `GET /healthz` | `Authorization: Bearer <TOKEN>` (except `/healthz`) |
| `8766` TCP (server) | Speaker → Server TCP | `stream-mic.sh` connects | Continuous microphone PCM stream | First line `<TOKEN>` + server source-IP allowlist |
| `8767` TCP (speaker) | Server → Speaker TCP | `control-loop.sh` (`nc -l`) | Tokenized commands (`IDLE`, `CHIME1`, `PLAY`, `VOLUME_SET`, …) | First field `<TOKEN>` |
| `8768` TCP (server) | Speaker → Server TCP | `control-command.sh` (`nc`) | Playback completion callbacks (`PLAY`, `STATUS`, `ERROR`) | Line format `<TOKEN> <WORD>` |
| `/tmp/hermes-control.sock` | Local on speaker | `hermes-control-armhf --daemon` | Button/volume/display/mute control API | Filesystem permissions `0600` |

All network ports and endpoints above (except fixed socket paths) are configured in `/data/hermes/hermes-speaker.conf` from `speaker/hermes-speaker.conf.example`:

| Config variable | Default | Consumed by |
|---|---|---|
| `HERMES_SERVER_IP` | `192.0.2.10` in `.example` (placeholder — **must edit**; scripts error if unset) | `control-command.sh`, `stream-mic.sh`, `ask-hermes.sh` |
| `HERMES_BRIDGE_HTTP_PORT` | `8765` | `control-command.sh`, `ask-hermes.sh` |
| `HERMES_BRIDGE_PCM_PORT` | `8766` | `stream-mic.sh` (also used by `stop-wake.sh` for exact `nc` cleanup) |
| `HERMES_CONTROL_PORT` | `8767` | `control-loop.sh` |
| `HERMES_CALLBACK_PORT` | `8768` | `control-command.sh` |
| `HERMES_TOKEN_FILE` | `/data/hermes/token` (default `$BASE/token`) | `control-command.sh`, `stream-mic.sh`, `ask-hermes.sh` |
| `HERMES_ALSA_CAPTURE_DEVICE` | `hw:0,3` | `stream-mic.sh`, `ask-hermes.sh`, `record-*.sh` |
| `HERMES_ALSA_PLAYBACK_DEVICE` | `hw:0,2` | `control-command.sh`, `ask-hermes.sh`, `record-wake-samples.sh` |
| `HERMES_MIC_FORMAT` | `S32_LE` | `arecord -f` in capture scripts |
| `HERMES_MIC_RATE` | `16000` | `arecord -r` in capture scripts and `auto-volume-local` frame size (`rate/5`) |
| `HERMES_MIC_CHANNELS` | `2` | `arecord -c` in capture scripts and `auto-volume-local` frame stride |
| `HERMES_MIC_CHANNEL` | `0` | Exported by `stream-mic.sh` to `auto-volume-local` (which input channel to estimate noise on) |
| `HERMES_ALSA_CARD` | `0` | `prepare-audio.sh` `amixer -c` |
| `HERMES_MIC_GAIN` | `8` | `prepare-audio.sh` `pdm gain` |
| `HERMES_NIGHT_MODE` | `off` | `night-guard.sh` (`off` or `schedule`) |
| `HERMES_NIGHT_START_HOUR`, `HERMES_NIGHT_END_HOUR` | `22`, `7` | `night-guard.sh` night window (local integer hours `0..23`) |
| `HERMES_NIGHT_GRANT_SECONDS` | `1800` | `night-guard.sh` grant default and top action button grant |
| `HERMES_AUTO_VOLUME_MIN`, `HERMES_AUTO_VOLUME_MAX` | `40`, `100` | Exported by `stream-mic.sh` to `auto-volume-local` startup calibration |
| `HERMES_AUTO_VOLUME_FLOOR_DB`, `HERMES_AUTO_VOLUME_CEIL_DB` | `-60.0`, `-39.0` | Exported by `stream-mic.sh` to `auto-volume-local` startup calibration |

Every script sources `$BASE/hermes-env.sh` via `BASE="${HERMES_BASE_DIR:-/data/hermes}"` (`HERMES_CONF="${HERMES_CONF:-$BASE/hermes-speaker.conf}"`), so overriding `HERMES_CONF` or `HERMES_BASE_DIR` is enough for isolated testing. On the speaker the C++ daemons also accept env path overrides (`HERMES_BASE_DIR`, `HERMES_TMP_DIR`, `HERMES_CONTROL_SOCKET`, `HERMES_INPUT_EVENT_MUTE`, `HERMES_INPUT_EVENT_KEYS`, `HERMES_DISPLAY_I2C_DEV`, `HERMES_AMP_I2C_DEV`) whose defaults match the production paths in the table above.

> **Server channel setting match:** in the server bridge (`server/speaker_audio_server.py`) `HERMES_MIC_CHANNEL` selects which stereo channel is fed to KWS/ASR. The server code fallback is `"1"` while production sets `HERMES_MIC_CHANNEL=0` in its service environment (and our speaker config defaults `HERMES_MIC_CHANNEL="0"` for local auto-volume). Set the **server** environment `HERMES_MIC_CHANNEL=0` explicitly and keep speaker `HERMES_MIC_CHANNEL` at `0` so KWS, ASR and local auto-volume listen to the same microphone channel (see [SERVER.md](SERVER.md)).

---

## 6. Wire protocols (exact strings verified in code)

This section is the authoritative protocol reference. Both scripts and C++ sources were cross-checked against the bridge (`server/speaker_audio_server.py`).

### 6.1 TCP control channel on the speaker (`HERMES_CONTROL_PORT`, default 8767)

- **Listener:** `control-loop.sh` runs `/sbin/busybox nc -l -p "$HERMES_CONTROL_PORT" -e "$BASE/control-command.sh"` one process at a time. Because `nc` accepts **one connection at a time** and `control-command.sh` runs `read -r AUTH COMMAND ARG`, clients must send **one line ending in `\n`** and close the connection (or `shutdown(SHUT_WR)`) promptly. A client that connects and never sends a newline blocks `read` and stalls new accepts until it disconnects.
- **Wire format (server → speaker):**
  ```text
  <TOKEN> <COMMAND>[ <ARG>]\n
  ```
  `AUTH` must equal the exact contents of `HERMES_TOKEN_FILE` (trailing newline stripped by `read`/`cat` command substitution). On mismatch or empty `COMMAND`, `control-command.sh` exits `1` immediately with no reply.
- **Return traffic on the 8767 socket:** `nc -e` connects socket stdout to script stdout. Commands that synchronously invoke `hermes-control-armhf` print its reply (`OK ...` or `ERR ...\n`) to the socket. Chime/LED commands (`SESSION`, `WHITE`, etc.) print nothing on success (their foreground `aplay` finishes before `control-command.sh` exits, delaying next accept by the chime duration ~0.3–0.5 s). `PLAY|STATUS` starts a detached subshell with stdout/stderr redirected to `/tmp/hermes-play.log` and returns **immediately with no bytes sent on the 8767 socket**. The bridge's `notify_speaker()` sends the line and closes without reading, so it works with both behaviors. For custom TCP clients, `VOLUME` status queries for the local daemon use `hermes-control-armhf STATUS` over SSH or local Unix socket (see below) — TCP `STATUS <id>` means *play status audio*, not *query status*.

#### Exact command set on TCP 8767

In the LED column, values shown assume **not muted**. **Mute LED override:** `led.sh` checks `/data/hermes/mic-muted` first and forces **orange (`48/16/0`)** for *any* requested color while muted (so `CHIME1` still plays sound and sets `ARMED` display, but LED stays orange until unmuted).

| Command line | LED (`led.sh`) | Display (`display-control.sh` → daemon) | Audio played (foreground `aplay -q -D hw:0,2` unless noted) | 8767 socket reply / 8768 callback |
|---|---|---|---|---|
| `<TOKEN> SESSION` | `white` (48/48/48) | `CLOCK` | `chime-session.wav` (quiet session tone) | None on success |
| `<TOKEN> WHITE` | `white` (48/48/48) | `CLOCK` | None | None |
| `<TOKEN> CHIME1` | `red` (48/0/0) | `ARMED <now+20>` (20 s countdown) | `chime-armed.wav` | None on success |
| `<TOKEN> CHIME2` | `blue` (0/0/48) | `BUSY <now>` (elapsed timer) | `chime-accepted.wav` | None on success |
| `<TOKEN> IDLE` | `off` (0/0/0) | `CLOCK` | None | None |
| `<TOKEN> FOLLOWUP` | `red` (48/0/0) | `ARMED <now+10>` (10 s countdown) | `chime-followup.wav` | None on success |
| `<TOKEN> TIMEOUT` | `off` (0/0/0) | `CLOCK` | `chime-timeout.wav` | None on success. Note: speaker implements `TIMEOUT`; current server sends `IDLE` when a session expires. |
| `<TOKEN> MUTE TOGGLE` | Set by daemon (`orange` on mute, `off` on unmute) | Unchanged (daemon `MUTE TOGGLE`) | None | Forwards `hermes-control-armhf` stdout (`OK muted=0` or `OK muted=1`) |
| `<TOKEN> MUTE <v>` where `<v>` is `ON`/`off`/`1`/`0` etc. | Daemon LED (`orange` if muted) | Unchanged | None | Calls `hermes-control-armhf MUTE SET <v>` → `OK muted=...` (or `ERR mute value`) |
| `<TOKEN> VOLUME_UP` | Unchanged | Transient volume display 2 s (`Auto` or number) | None | `hermes-control-armhf VOLUME UP` reply (`status()` line) |
| `<TOKEN> VOLUME_DOWN` | Unchanged | Transient volume display 2 s | None | `hermes-control-armhf VOLUME DOWN` reply (`status()` line) |
| `<TOKEN> VOLUME_SET <n\|AUTO>` | Unchanged | Transient volume display 2 s | None | `hermes-control-armhf VOLUME SET <n\|AUTO>` reply (`status()` line or `ERR volume value`) |
| `<TOKEN> TEXT <seconds> <words...>` | Unchanged | `DISPLAY TEXT <seconds> <words...>` (1–60 s, up to 64 glyphs, scrolls if >4 chars) | None | `hermes-control-armhf DISPLAY TEXT ...` reply (`OK display=TEXT` or `ERR ...`) |
| `<TOKEN> DISPLAY_RAW <seconds> <m0> <m1> <m2> <m3>` | Unchanged | `DISPLAY RAW <seconds> <4 masks>` (1–60 s) | None | `hermes-control-armhf DISPLAY RAW ...` reply (`OK display=RAW` or `ERR ...`) |
| `<TOKEN> VOLUME <n>` | Unchanged | Unchanged unless daemon changes display | None | Runs `volume-guard.sh set-auto <n>` → `hermes-control-armhf VOLUME CANDIDATE <n>`: updates AUTO candidate target (snapped to 10) and applies it **only if mode is `AUTO`**. Does **not** switch manual mode or set manual volume. |
| `<TOKEN> PLAY <result_id>` | `green` (0/48/0) in worker | `PLAY <now>` in worker | Fetches WAV then `aplay -q -D <playback>` in background | **No reply on 8767.** Sends `<TOKEN> PLAY\n` to server:8768 on success, `<TOKEN> ERROR\n` on failure. |
| `<TOKEN> STATUS <result_id>` | `green` (0/48/0) in worker | `PLAY <now>` in worker | Fetches WAV then `aplay -q -D <playback>` in background (identical playback path to `PLAY`) | **No reply on 8767.** Sends `<TOKEN> STATUS\n` to server:8768 on success, `<TOKEN> ERROR\n` on failure. |

**What server sends when (verified against `realtime_whisper_wake.py` and `speaker_audio_server.py`):**
- Startup sends `IDLE`.
- Opening white session: `SESSION` (with quiet chime) or `WHITE` (silent session renewal/return).
- Opening red command input: `CHIME1` (sets 20 s display countdown; server manages acoustic timeout itself).
- Accepting command: `CHIME2` (blue, accepted chime, BUSY elapsed counter).
- Follow-up listen window: `FOLLOWUP` (red, follow-up chime, 10 s display countdown).
- Session timeout / return to idle: `IDLE` or `WHITE` depending on session state.
- Assistant voice reply ready: `PLAY <result_id>`; proactive status announcement via `/v1/audio/say`: `STATUS <result_id>`.

#### Exact `PLAY` / `STATUS` download, playback and callback behavior

1. `<ARG>` is `<result_id>` — a 32-character lowercase hex string (`uuid.uuid4().hex` from server). `control-command.sh` validates `<ARG>` against `[0-9A-Za-z-]` (non-empty, rejects slashes/metacharacters) before use.
2. **Exact HTTP URL:**
   ```text
   http://<HERMES_SERVER_IP>:<HERMES_BRIDGE_HTTP_PORT>/v1/audio/result/<result_id>
   ```
   **There is NO `.wav` suffix on `<result_id>` in the URL path.** Verified in `control-command.sh` and in server route `re.fullmatch(r"/v1/audio/result/([0-9a-f]{32})", self.path)`. Appending `.wav` causes HTTP 404!
   Request headers: `Authorization: Bearer <TOKEN>` and curl flags `-fsS --max-time 40`. Server responds `200 audio/wav` and **unlinks the result file after serving it**.
3. Output file: `mktemp "$TMP_DIR/hermes-reply.XXXXXX"` (unique 0600 file per worker, so overlapping commands cannot clobber one another's temp file; removed when worker exits).
4. Retries and worker concurrency:
   - Before starting, it reads `/tmp/hermes-aplay.pid` and `/tmp/hermes-play-worker.pid`. It signals an old `aplay` PID **only** if `/proc/<pid>/cmdline` contains `aplay`, and an old worker PID **only** if different from `$$` and its `/proc/<pid>/cmdline` contains `control-command.sh` (PID-reuse safe).
   - New background subshell writes its PID (`$!` written by parent) to `hermes-play-worker.pid`, sets LED `green` and display `PLAY <epoch>`.
   - Up to **3 attempts** (`attempt` 1..3), `sleep 1` after a failed attempt. An attempt succeeds only if `curl` exits 0 **and** the output file is non-empty (`-s`) **and** `aplay` exits 0 (`wait` on background `aplay` PID).
   - `hermes-aplay.pid` cleanup is guarded so an old worker's exit trap never deletes a newer worker's PID file.
5. **Exact callback to server port `HERMES_CALLBACK_PORT` (default 8768):**
   - On playback success (command was `PLAY`): one TCP connection to `<HERMES_SERVER_IP>:8768` sending exactly:
     ```text
     <TOKEN> PLAY\n
     ```
   - On playback success (command was `STATUS`): sends `<TOKEN> STATUS\n`.
   - On failure of all 3 attempts (download or playback): sends `<TOKEN> ERROR\n`.
   - Sent via `"$BUSYBOX" nc "$HERMES_SERVER_IP" "$HERMES_CALLBACK_PORT"` (default `/sbin/busybox nc`, env override `HERMES_BUSYBOX` for tests). Nothing is read back on this connection.
   - Server `playback_done_server()` accepts only lines with 2 whitespace tokens where `line[0] == TOKEN` and `line[1]` is in `{"PLAY", "STATUS", "ERROR"}` and peer IP equals configured speaker IP. `PLAY`/`STATUS` are delivered to its event queue as `("DONE", "PLAY")` / `("DONE", "STATUS")` (which renews or opens follow-up per server state machine), and `ERROR` as `("ERROR", "")` (bridge restores session/IDLE per server logic). On `ERROR`, `control-command.sh` itself does not reset LED/display; the server normally follows with `WHITE` or `IDLE`.
   - **Subtle retry interaction (documented from code):** because server deletes the result WAV after the first successful GET, if download #1 succeeded but `aplay` failed (e.g. device busy), retry #2 requests a file that the server already deleted and gets HTTP 404; after 3 attempts the speaker reports `ERROR`. Keeping `hw:0,2` exclusive (stock audio services masked, only one playback worker active) prevents this situation in normal operation.

### 6.2 Local Unix socket API (`/tmp/hermes-control.sock`)

Implemented by `hermes-control-daemon.cpp` and shared by all compatibility wrappers (`mute-guard.sh`, `volume-guard.sh`, `display-control.sh`).

- **Transport:** `AF_UNIX`, `SOCK_STREAM`, filesystem node `/tmp/hermes-control.sock` mode `0600` (unlinked on daemon start and clean exit).
- **Server side (`hermes-control-armhf --daemon`):**
  - Single-threaded event loop (`poll` on socket + `event0` + `event2`; timeout 100 ms normally, 25 ms while display animates or clock sequence active). Also reaps child processes with `waitpid(-1, ..., WNOHANG)` every loop iteration.
  - On accept: `SO_RCVTIMEO` = 200 ms, performs **one** `recv` of at most 4096 bytes, dispatches `request(...)`, performs one `send(..., MSG_NOSIGNAL)` of `<reply>\n`, and closes client fd.
  - Command line is split on whitespace (`istringstream >>`), collapsing multiple spaces/tabs. Never pass embedded newlines for multiple commands on one connection.
- **Client side (`hermes-control-armhf [ARGS...]`):**
  - Joins `argv[1..]` with single spaces (default `STATUS` when run with no arguments), appends `\n`, connects to socket, sends once, performs one `recv` into 4096-byte buffer, prints received string verbatim.
  - **Exit codes:** `0` if response starts with `OK`, `2` if response does not start with `OK` (e.g. `ERR ...`), `1` on socket/connect/send/recv failure (prints `control daemon unavailable: ...` on connect failure).

#### Local socket command reference

`mode` in `status()` is `AUTO` or the current manual volume integer (`0..100` in steps of 10). Full `status()` reply line format:

```text
OK muted=<0|1> mode=<AUTO|0..100> auto_target=<0..100> inputs=<0|1> display=<CLOCK|ARMED|BUSY|PLAY|VOLUME|TEXT|RAW> generation=<N>
```

`inputs` is `1` only when **both** `event0` and `event2` fds are currently open. `generation` increments on every display mode/clock reset. Example:

```text
OK muted=0 mode=AUTO auto_target=40 inputs=1 display=CLOCK generation=3
```

| Command | Effect | Exact reply on success | Possible `ERR ...` replies |
|---|---|---|---|
| `PING` | Liveness check | `OK pong` | — |
| `STATUS` | Return `status()` line | `OK muted=...` | — |
| `MUTE` or `MUTE GET` | Query mute flag | `OK muted=<0\|1>` | — |
| `MUTE TOGGLE` | Toggle mute state (`setMute(!muted())`) | `OK muted=<0\|1>` | — |
| `MUTE SET <v>` | `<v>` in `1`, `ON`, `on` → mute; `0`, `OFF`, `off` → unmute. Idempotent. | `OK muted=<0\|1>` | Invalid value: `ERR mute value`; missing/bad args (`MUTE SET`, `MUTE BAD`): `ERR mute syntax` |
| `VOLUME` or `VOLUME GET` | Return `status()` line | `status()` line | — |
| `VOLUME UP` | Step manual up 10 (or from 100 into `AUTO`; in `AUTO` stays `AUTO`) | `status()` line | — |
| `VOLUME DOWN` | Step down 10 (from `AUTO` goes to manual `100`, then `90..0`) | `status()` line | — |
| `VOLUME RESTORE` | Re-apply current mode volume to TAS5805 (`AUTO` → `autoTarget()`, else `manualVolume()`) | `status()` line | — |
| `VOLUME CANDIDATE <n>` or `VOLUME AUTO <n>` | `n` integer `0..100`, snapped via `snapStep10` to 10. Saved to `/tmp/hermes-auto-volume-target`. Applied to TAS5805 **immediately only when `autoMode()` is true**; never changes `volume-state` or `manual-volume`. | `status()` line | Invalid/missing arg where syntax branch matches (`n` not 0..100 digits) → `ERR volume target`; wrong token count (`VOLUME CANDIDATE` alone) → `ERR volume syntax` |
| `VOLUME SET <n\|AUTO>` | `AUTO` → saves `volume-state=AUTO` and applies `autoTarget()`. Integer `0..100` → snapped to 10, saved to `manual-volume` and `volume-state` and applied. Shows transient 2 s volume display. | `status()` line | `ERR volume value` (non-digit or >100), `ERR volume syntax` (missing arg / unknown subcommand) |
| `DISPLAY` or `DISPLAY STATUS` | Return `status()` line | `status()` line | — |
| `DISPLAY CLOCK` | `beginClock()` (stock `2→3→6` sequence + brightness IPC 68) | `OK display=CLOCK` | — |
| `DISPLAY ARMED <epoch>` | Countdown `max(0, epoch - now)` as zero-padded `%04d` (`0..9999`), re-rendered every 1 s | `OK` | Non-integer or missing arg → `ERR display syntax` |
| `DISPLAY BUSY <epoch>` | Elapsed `max(0, now - epoch)` as `%04d` (`0..9999`), every 1 s | `OK` | `ERR display syntax` |
| `DISPLAY PLAY <param>` | Cycles `0001`, `0010`, `0100`, `1000` every 500 ms (`param` recorded in state file; integer required) | `OK` | `ERR display syntax` |
| `DISPLAY VOLUME <sec> <text>` | Transient volume display: `sec` integer `1..60`, `text` 1–4 glyph characters (right-aligned in 4 digits). On expiry returns to `CLOCK`. | `OK display=VOLUME` | Bad `sec`/length (`DISPLAY VOLUME` with 4 tokens): `ERR volume display`; unsupported char: `ERR unsupported glyph`; wrong token count: `ERR display syntax` |
| `DISPLAY TEXT <sec> <words...>` | Transient text display: `sec` `1..60`, joined words 1–64 glyph characters. If >4 chars: tape `"   " + text + "   "` scrolled 4-char window every 350 ms. On expiry returns to `CLOCK`. | `OK display=TEXT` | Bad `sec`/length (`text` 1..64) or glyph: `ERR text arguments` / `ERR unsupported glyph`; fewer than 4 tokens (`DISPLAY TEXT 5`) → `ERR display syntax` |
| `DISPLAY RAW <sec> <m0> <m1> <m2> <m3>` | Raw 7-segment bitmasks (`strtoul` base 0, so `0x..` allowed; each masked with `& 0x7f`), shown for `sec` `1..60` s, then `CLOCK`. | `OK display=RAW` | Bad `sec` (`1..60`): `ERR raw timeout`; bad mask token (`zz` etc.) or wrong token count: `ERR display syntax` |

Any other command returns `ERR unknown command`; an empty/whitespace line returns `ERR empty`.

---

## 7. Volume control (manual and external)

### Physical gain register — never `amixer Master`

- The ALSA control `Master` in `/etc/asound.conf` is a dummy OEM `softvol` whose slave is `null`. Playback through `hw:0,2` bypasses both that `Master` and `Factory` softvol — `amixer sset Master` has **no audible effect**. Never use `amixer` to set playback volume.
- `prepare-audio.sh` runs `amixer -c "$HERMES_ALSA_CARD" sset 'SPK unmute' on` (hardware output switch needed for audible sound) and never sets `Master`.
- Real volume is TAS5805 `DIG_VOL_CTL` register **`0x4C`** written over SMBus `I2C_SMBUS_BYTE_DATA` on **`/dev/i2c-0` at slave address `0x2c`**, owned exclusively by `hermes-control-armhf --daemon` (it opens and claims `0x2c` at startup and also writes `0x00` to register `0x00` at init to select book 0/page 0 context).
- Mapping for integer level `value` in `0..100`:
  - `value == 0` → register byte `0xFF` (digital mute).
  - `1 <= value <= 100` → `reg = 0x94 - value` (`0x94` = 148). At `value = 100` → `reg = 0x30` = **0 dB**. Each LSB is **0.5 dB** of attenuation, so a 10-unit step of `value` = **5 dB**. Examples: `90` → `0x3a` (-5 dB), `40` → `0x6c` (-30 dB), `1` → `0x93` (-49.5 dB).

### Dial model and persisted state

- Axis (like a physical dial with `AUTO` above 100 at position 110):
  ```text
  0 <-> 10 <-> 20 <-> ... <-> 90 <-> 100 <-> AUTO
  ```
  - `+` (`volumeUp`): in manual `<100` adds 10; at manual `100` switches to `AUTO` (applies current `autoTarget()`); when already `AUTO`, stays `AUTO` (shows `Auto`).
  - `−` (`volumeDown`): in `AUTO` switches to manual `100` (saves `manual-volume=100` and `volume-state=100`); in manual subtracts 10 down to `0` (`0` stays `0`).
  - Physical volume buttons trigger only on `event.value == 1` (single press, no autorepeat while held).
- Snapping: `snapStep10(value)` = `clamp(((value + 5) / 10) * 10, 0, 100)` (nearest multiple of 10, half rounds up, e.g. `24`→`20`, `25`→`30`, `37`→`40`).
- Files:
  - `/data/hermes/volume-state`: `AUTO` or integer string (`"40"` etc.). `autoMode()` is true iff file content is exactly `AUTO`.
  - `/data/hermes/manual-volume`: last manual level, never written by auto-volume candidates. Read by `manualVolume()` first; fallback is numeric `volume-state`; fallback default `60`.
  - `/tmp/hermes-auto-volume-target`: current auto target on tmpfs. `Daemon::autoTarget()` reads it and returns `snapStep10`; if missing/invalid it defaults to **`50`**.
- On volume change (`volumeUp`/`volumeDown`/`VOLUME SET`) display briefly shows `Auto` (in AUTO mode) or the manual number for 2 s (without leading zeros; text rendered through `glyph()`), then returns to clock.
- On daemon startup `restoreVolume()` applies saved `volume-state` (auto target if `AUTO`, else manual volume) to TAS5805, so power cycle restores the user's volume mode.

### External volume control (wrappers, local CLI, TCP 8767)

| Want to do | Local on speaker (CLI / script) | Via TCP 8767 from server |
|---|---|---|
| Set manual volume `n` (snapped to 10) | `hermes-control-armhf VOLUME SET <n>` or `volume-guard.sh set <n>` | `<TOKEN> VOLUME_SET <n>` |
| Switch to `AUTO` mode | `hermes-control-armhf VOLUME SET AUTO` or `volume-guard.sh set AUTO` | `<TOKEN> VOLUME_SET AUTO` |
| Volume `+10` / `-10` | `volume-guard.sh up` / `volume-guard.sh down` | `<TOKEN> VOLUME_UP` / `<TOKEN> VOLUME_DOWN` |
| Re-apply saved volume to TAS5805 | `volume-guard.sh restore` (`VOLUME RESTORE`) | — |
| Update AUTO candidate target only (applies if already in AUTO) | `volume-guard.sh set-auto <n>` (`VOLUME CANDIDATE <n>`) | `<TOKEN> VOLUME <n>` |
| Read status | `volume-guard.sh status` (prints `mode=<...> auto_target=<...> volume_up=<0/1> volume_down=<0/1>` from daemon `inputs` field) or `volume-guard.sh status-full` (raw daemon `STATUS`) | Use SSH `hermes-control-armhf STATUS` (or local socket). TCP `STATUS` plays audio instead! |
| Mute / unmute / toggle | `mute-guard.sh set 1`, `mute-guard.sh set 0`, `mute-guard.sh toggle`; `mute-guard.sh status` → `muted=<0/1> listener=<0/1>` (`listener` reflects daemon `inputs`), `status-full` | `<TOKEN> MUTE 1`, `<TOKEN> MUTE 0`, `<TOKEN> MUTE TOGGLE` (also accepts `ON`/`OFF`/`on`/`off` for SET) |

`volume-guard.sh` and `mute-guard.sh` also support `ensure-daemon`/`ensure-daemons` (runs `hermes-control-daemon.sh ensure`) and `status-full`. The retired pre-daemon shell implementations are not installed; `hermes-control-daemon.sh` automatically cleans up any leftover pre-daemon `input-key-listener`/`display-loop` processes on `ensure` by pidfile + `cmdline` verification.

---

## 8. Local auto-volume (`auto-volume-local-armhf`)

Auto-volume runs **on the speaker in C++17** with no Python and no network calls of its own (all it needs from outside is the `arecord` pipe and local Unix socket to the daemon). Remote Python auto-volume on the server is optional fallback only (`HERMES_AUTO_VOLUME_REMOTE`, default off on the bridge — see [SERVER.md](SERVER.md)).

### 8.1 Pipeline placement and PCM transparency

In `stream-mic.sh`:
```sh
(
  cat "$HERMES_TOKEN_FILE"
  echo
  arecord -q -D "$HERMES_ALSA_CAPTURE_DEVICE" -f "$HERMES_MIC_FORMAT" -r "$HERMES_MIC_RATE" -c "$HERMES_MIC_CHANNELS" -t raw \
    | "$BASE/auto-volume-local-armhf"
) | /sbin/busybox nc "$HERMES_SERVER_IP" "$HERMES_BRIDGE_PCM_PORT"
```

- Token + newline are written directly by the subshell to `nc` **before** `arecord` starts, never passing through `auto-volume-local`.
- For every `read()` chunk from stdin, `auto-volume-local` calls `writeAll(STDOUT_FILENO, ...)` **first** (handling partial writes and `EINTR`) and only then runs sample analysis on a copy in memory. It never adds queueing/buffering delay to the KWS stream and never alters a single PCM byte.
- If writing to stdout fails (e.g. `nc` exited because server closed connection), `auto-volume-local` exits `0` immediately, allowing the pipeline to tear down and `stream-mic.sh` to sleep 1 s and reconnect.
- When `arecord` stops/closes its stdout, `auto-volume-local` reads EOF (`n == 0`) and exits `0` cleanly.

### 8.2 Byte-stream framing fix (known leftover / `3200` stall defect)

**Original defect:** the pre-fix code handled partial trailing bytes (`leftover` buffer, `1..7` bytes) in a separate block *outside* the main sample loop's `if (++frame_samples == 3200)` check. If the sample that completed frame #3200 arrived split across two `read()` calls (its first 1–7 bytes at the tail of read A and remaining bytes at the start of read B), that 3200th sample incremented `frame_samples` to `3200` **without** emitting the frame and **without** resetting `frame_samples = 0`. On the next full sample in read B, `++frame_samples` became `3201`, and because the check was exact `== 3200`, it **never matched again** — `frame_samples` grew unboundedly while PCM pass-through continued normally. Auto-volume silently stopped updating forever (a dead-estimator / stalled-alignment failure that was invisible on the audio stream).

**Fix in `src/auto-volume-local.cpp`:**
- All byte-to-sample assembly is centralized in a pure, unit-tested class `StereoChannelAccumulator`:
  - Buffers bytes in `pending_` until one full interleaved stereo frame (`channels * 4` bytes) is present. `leftoverBytes()` is therefore always `< 8` (for stereo) after every call — never overflows.
  - Every extracted sample — whether completed from buffered leftover bytes or read directly from the new chunk — is fed into the **single** `addSample()` method.
  - `addSample()` checks `while (frame_samples_ >= samples_per_frame_)` (`>= 3200` for default 16 kHz 0.2 s frames) and emits `PcmFrameStats{rms, abs_mean, window_rms}`, resetting `frame_samples_`, `sum_`, `sq_sum_` each time it fires. Using `>=` plus a loop guarantees deterministic frame consumption even at exact boundary crossings and can never leave `frame_samples_` above `samples_per_frame_`.
  - Channel index (`channel_`) and channel count (`channels_`, `1..4`) are constructor parameters so `HERMES_MIC_CHANNEL` selects which 4-byte lane of each interleaved frame is measured (default `0`).
- Regression coverage in `tests/test_auto_volume_local.cpp`:
  - Pinpoint boundary test: pushes `3199*8 + 5` bytes (leaving `frame_samples=3199`, `leftover=5`), then the remaining `3` bytes of sample #3200 → asserts frame emitted immediately, RMS equals exact sample amplitude, `frameSamples()==0`, `leftoverBytes()==0`.
  - Extra-trailing-bytes case (`8*3200 + 13` bytes) → exactly 1 new frame and `13` extra bytes accounted (`1` full sample + `5` leftover bytes).
  - 14 fixed awkward chunk sizes (`1, 2, 3, 5, 7, 8, 9, 13, 63, 1023, 25601, 25613, 65535, 65537` bytes) plus 20 randomized chunking seeds on both channel 0 and channel 1 → after **every** chunk asserts `totalSamples == bytes_fed/8`, `leftoverBytes == bytes_fed%8`, `totalFrames == totalSamples/3200`, `frameSamples == totalSamples%3200` and `emitted == totalFrames` (mathematically excludes stalls, drops or duplicates).
- Verified on real binaries: native x86 and cross-compiled ARM (under `qemu-arm-static`) both pass byte-identical stdout checks on 250,000-byte inputs fed as fragmented pipes (`25597 + 3 + remaining` bytes) and exit `0` on EOF.

### 8.3 Noise-frame estimator parameters and exact algorithm

Each completed mono frame of `3200` channel samples (at 16 kHz) yields `rms` and `abs_mean` (`|mean|`) on the **16-bit-equivalent scale** (raw `int32` divided by `65536.0`, so full-scale `32768` = `0 dBFS`).

Default `AutoVolumeLocalEstimator::Config` values (and `main` initial calibration from env):

| Parameter | Default | Meaning |
|---|---|---|
| `window_seconds` | `8.0` | Sliding history window for background frames (`prune` drops entries with timestamp `< now - 8.0`) |
| `frame_seconds` / `frame_samples` | `0.2` / `3200` | 0.2 s per analysis frame (`rate / 5` from `HERMES_MIC_RATE`) |
| `minimum_settle_seconds` | `6.0` | After any window reset, frames are ignored entirely for 6 s before collection begins |
| `minimum_background_seconds` | `1.5` | Minimum acoustic history before estimating: `static_cast<size_t>(1.5 / 0.2)` = `size_t(7.5)` = **7 frames** (integer truncation drops the `.5`, giving ≥ 1.4 s of acoustic frames, not 8) |
| `update_interval` | `2.5` s | Minimum time between target evaluations (checked after computing p40; `last_update_` resets to 0 on window reset) |
| `minimum_volume`, `maximum_volume` | `40`, `100` | Allowed auto target bounds (env `HERMES_AUTO_VOLUME_MIN` / `MAX` override at startup) |
| `floor_db`, `ceil_db` | `-60.0`, `-39.0` dBFS | Mapping endpoints: `floor_db` → `min_v`, `ceil_db` → `max_v` (env `HERMES_AUTO_VOLUME_FLOOR_DB` / `CEIL_DB` override at startup). Field-calibrated values used live on test hardware were `-60.5` → `40` and `-43.3` → `100` (section 8.5). |
| `hysteresis_db` | `4.5` | **Compared in target units (volume points), not dBFS**, against `raw_target` (historical field name). If `abs(raw_target - last_target) <= 4.5`, target does not move. |
| `max_background_rms` | `5000.0` | RMS above `5000` (`20*log10(5000/32768)` ≈ `-16.33 dBFS`) is treated as speaker TTS/chime or loud transient, never room background → resets window |
| `max_step` | `20` | Maximum target change per accepted update (in volume units, rounded to 10-unit steps, so at most 20 = two 10-steps per update) |

Per-frame flow in `observeFrame(rms, abs_mean, now, background)`:

1. If `rms > 5000.0`, force `background = false`.
2. If `!background` → `resetWindow(now)` (clears frame/gate/DC deques, sets `settle_start_ = now`, `last_update_ = 0.0`) and return no target. **`background` passed by `main` is:**
   ```text
   (volume-state == "AUTO") AND (mic-muted file does NOT exist) AND (/tmp/hermes-display-state starts with "CLOCK")
   ```
   Therefore auto-volume **never** raises volume while the speaker itself is in `ARMED`, `BUSY`, `PLAY` or showing a `VOLUME`/`TEXT` overlay, while muted, or while in manual mode. Every transition into a non-base display state or non-AUTO mode resets the 8 s window and restarts the 6 s settle timer.
3. During the 6 s settle period (`now - settle_start_ < 6.0`) return no target (no frames recorded yet).
4. Prune entries older than `now - 8.0`, then classify the frame:
   - `rms < 5.0` → push timestamp to `gate_ts_` (near-digital-silence / flatline gate frames; **never** lowers target to chase silence).
   - `abs_mean > 0.45 * rms` → push timestamp to `dc_ts_` (DC-dominated frames from filter step bursts / PDM pop; never treated as acoustic background).
   - Otherwise → acoustic frame: `db = 20 * log10(max(rms, 1.0) / 32768.0)` appended to `frames_` with timestamp `now`.
5. Dead-line / flatline guards:
   - Compute `total = frames + gate + dc`. If `total >= 15` and `(gate + dc) / total > 0.85` → return no target (over 85% non-acoustic frames in the 8 s window → never adjust volume on a dead/bursting PDM line).
   - Require acoustic frame count `frames_.size() >= minimum_frames` (`static_cast<size_t>(1.5/0.2)` = `size_t(7.5)` = `7` frames).
6. Level percentile: sort `frames_` dB values ascending; pick index `idx = min(size - 1, floor(size * 0.4))` → **40th percentile** background level `level_db` (robust to brief speech clicks without dropping to pure silence).
7. Throttle by `update_interval`: if `last_update_ != 0.0` and `now - last_update_ < 2.5` → return no target. Otherwise set `last_update_ = now`.
8. Scale mapping:
   - `fraction = clamp((level_db - floor_db) / max(1e-6, ceil_db - floor_db), 0.0, 1.0)`
   - `raw_target = min_v + fraction * (max_v - min_v)` (continuous value in `40..100` by default)
   - `desired_step = snap10(int(floor(raw_target/10 + 0.5)) * 10)` (nearest 10 within `[min_v, max_v]`)
9. Hysteresis and step limiting:
   - If `last_target_` has a value:
     - If `abs(raw_target - last_target) <= 4.5` → keep `last_target`.
     - Else `delta = clamp(desired_step - last_target, -20, +20)`, `target = last_target + lround(delta/10.0)*10`, clamped to `[min_v, max_v]`.
     - Return no target if `target == last_target`; otherwise store and return `target` (and log `AUTO local target=<n> (<db> dBFS, rms=<rms>)` to stderr).
   - If `last_target_` is not seeded (fresh estimator without prior target): first target is `desired_step` directly (no `max_step` ramp needed on first estimate).

### 8.4 Startup seeding and synchronization

- On startup `main` reads `/tmp/hermes-auto-volume-target` (`readTrimmed`); if it contains a valid integer `0..100`, calls `estimator.seedTarget(parsed)` which snaps to 10 and clamps to `[40, 100]` and sets `last_target_`. This avoids jumping to an extreme right after a stream reconnect. If no valid saved target exists, `last_target_` starts unset (first frame after settle jumps directly to `desired_step`).
- If `/data/hermes/volume-state` is already `AUTO` at process start, `main` immediately sends `VOLUME CANDIDATE <seed>` to the daemon (using `lastTarget().value_or(40)`, so `40` when unseeded) to align daemon's target file and the TAS5805 gain register before any 8 s window has elapsed.
- Sending to the daemon is fire-and-forget and **non-blocking** so it can never stall audio: `socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0)`, `connect` (accepting `EINPROGRESS`/`EAGAIN`/`EWOULDBLOCK`), one `send(..., MSG_NOSIGNAL | MSG_DONTWAIT)` of `"VOLUME CANDIDATE <n>\n"`, then immediate `close()` (queued data still delivers on Unix stream sockets even after peer close; even if a candidate were dropped, next update 2.5 s later re-sends).

### 8.5 Live calibration without restarting the stream

`/data/hermes/auto-volume-config` (path `base_dir + "/auto-volume-config"`) can override the scale while streaming:

```sh
# Format: <min_volume> <max_volume> <floor_db> <ceil_db>
echo '40 100 -60.5 -43.3' > /data/hermes/auto-volume-config
```

- Read at most once per second (`now - last_cfg_check >= 1.0` checked on completed 0.2 s PCM frames).
- Content is parsed with `sscanf("%d %d %lf %lf")` — all 4 fields must be present.
- Validation in `updateCalibration`: `0 <= min_v`, `max_v <= 100`, `min_v < max_v`, and `ceil_d > floor_d + 5.0` (span must exceed 5 dB). Invalid values are silently ignored and the previous calibration stays active.
- To revert to config-file defaults, remove `auto-volume-config` (note: already-applied calibration in a running process stays until next valid file or stream restart) or write your desired defaults into the file.

---

## 9. Night gate (`night-guard.sh`) — exact behavior

Default configuration sets **`HERMES_NIGHT_MODE="off"`**, matching production where microphone and voice pipeline run **24/7** (`allowed()` always exits `0`).

Commands:
- `night-guard.sh status` → prints one line:
  ```text
  night=<0|1> allowed=<0|1> now=<epoch> override_until=<epoch> mode=<off|schedule>
  ```
  (`night` reflects the configured hour window regardless of mode, `allowed` is actual gate decision.)
- `night-guard.sh is-night` / `allowed` → exit status `0`/`1` only (silent).
- `night-guard.sh grant [seconds]` → default `seconds` is `HERMES_NIGHT_GRANT_SECONDS` (1800). Validates numeric (exit `2` on non-numeric). Only writes `$BASE/night-until` when `is_night` is currently true (`now + seconds`); during daytime hours it is a no-op returning `0`. Logs to `/tmp/hermes-night-guard.log`.
- `night-guard.sh ensure-daemons` → runs `hermes-control-daemon.sh ensure` and starts `night-guard.sh daemon` in background if `night-schedule.pid` is not alive with matching `night-guard.sh daemon` cmdline.
- `night-guard.sh stop` → stops the schedule daemon by `night-schedule.pid` after verifying cmdline (used by `deploy.sh` before restarting).
- `night-guard.sh input [eventN]` → legacy standalone `input-key-listener-armhf` binding (code 139) — **do not run** alongside `hermes-control-armhf --daemon`; physical top button is already handled by the C++ daemon.

With `HERMES_NIGHT_MODE="schedule"`:
- `is_night` window logic for integer hours `START` (`0..23`) and `END` (`0..23`):
  - `START == END` → never night (empty window).
  - `START > END` (overnight, e.g. `22`→`7`) → night if `hour >= START || hour < END`.
  - `START < END` (same-day window, e.g. `1`→`6`) → night if `hour >= START && hour < END`.
  - Hour bounds `[START, END)` (start inclusive, end exclusive). Non-integer or out-of-range hours cause the script to exit `2` with an error on stderr.
- `allowed()` outside night hours always returns `0`. Inside night hours returns `0` only when `override_until > now` (strictly greater — expires exactly at `night-until` timestamp), otherwise returns `1`.
- Invalid `HERMES_NIGHT_MODE` (anything other than `off` or `schedule`) exits `2` with an error rather than silently failing open or closed.
- The background `daemon` acts **only on transitions** of `allowed()` (checked every 5 s), so a manual `stop-wake.sh` during an allowed period is not immediately restarted by the night daemon.

---

## 10. Top RGB LED, buttons and display (summary)

Full protocol/register/key documentation is in [DISPLAY-AND-BUTTONS.md](DISPLAY-AND-BUTTONS.md); key facts for speaker software:

- **Top RGB LED:** `led.sh` writes `/sys/class/leds/{red,green,blue}/brightness`. Colors: `red` 48/0/0, `green` 0/48/0, `blue`/`on` 0/0/48, `white` 48/48/48, `orange` 48/16/0, `off` 0/0/0. When `mic-muted` exists, `led.sh` forces `orange` regardless of argument.
  - C++ daemon `setLed()` writes orange (`48/16/0`) when `mic-muted` exists and `off` (`0/0/0`) when unmuted — it only touches LED sysfs on mute changes, startup and boot (it does not fight `led.sh` state colors during normal conversation except on transitions of mute).
  - Note interaction: when muted via button, daemon sets orange LED and stops `stream-mic.sh`. When unmuted via button, daemon removes `mic-muted`, sets LED off, and starts `stream-mic.sh` **only if** `night-guard.sh allowed` succeeds **and** `control.pid` points to a live process whose `cmdline` contains `control-loop.sh`. So unmuting while wake service is stopped does not start mic streaming.
- **Mute input:** `event0`, `EV_KEY`, code `116` (`KEY_POWER`), **latching physical switch**: each click produces one event alternating `value=1` (latched closed, GPIO low → `setMute(true)`) and `value=0` (unlatched open, GPIO high → `setMute(false)`). `value=2` autorepeat ignored. `setMute` is idempotent and stops stream before completing state transition (LED updated first for zero-perceived-lag response). While muted, daemon stops stream process group and any `arecord` on the configured capture device.
- **Volume inputs:** `event2`, codes `115` (`+`) and `114` (`-`), `value == 1` only.
- **Top action button:** `event2`, code `139` (`0x8b`, `KEY_MENU`):
  - Press (`value == 1`): calls `night-guard.sh grant` (applies configured `HERMES_NIGHT_GRANT_SECONDS`; no-op during day or in `off` mode beyond possible override file write during night hours) and shows current snapped `auto_target` as a plain number while held (holds a 5 s display expiry refreshed every 100 ms loop tick; updates number live if target changes).
  - Release (`value == 0`) while held: shows transient 2 s current mode (`Auto` or manual level).
- **Mutual exclusion warnings:**
  - Never run `input-key-listener-armhf` or `mute-guard.sh input`/`night-guard.sh input` in parallel with `hermes-control-armhf --daemon` — both would read the same evdev events and double-toggle mute/volume. (`hermes-control-daemon.sh ensure` kills legacy listeners by pidfile+cmdline automatically.)
  - Never run `display-loop.sh` in parallel with `hermes-control-armhf --daemon` — both write the IS31FL3236 directly over I2C.
  - `input-key-listener-armhf` and `input-event-logger-armhf` check `sizeof(struct input_event) == 16` (ARM 32-bit layout) and exit `2` on 64-bit hosts — run them on the speaker, not x86_64.

---

## 11. Chimes (`assets/` → `/data/hermes/`)

All five chimes are pure synthesized sine tones (no speech, no microphone recordings). They are **48 kHz, 2 channels (dual mono: left sample == right sample), 16-bit signed little-endian PCM (`S16_LE`)**, standard 44-byte RIFF/WAVE header, matching the speaker's native playback format on `hw:0,2` (played with `aplay -q -D hw:0,2`). Each note applies a **15 ms linear fade-in** and **50 ms linear fade-out** to prevent clicks. Peak amplitude `0.18` = sample peak `5898` (`int(32767 * 0.18)`).

| File | Notes `(freq Hz, duration s)` with inter-note silence | Amplitude (peak sample) | Duration / frames / bytes | SHA-256 |
|---|---|---|---|---|
| `chime-armed.wav` | `660 (0.12s)` + 35 ms gap + `880 (0.18s)` (ascending interval) | `0.18` (5898) | 0.335 s / 16080 / 64364 | `d2a3b90b4a653be2d3541df27c2a4e1bb810e6c39599edae43f83d80a2a39da6` |
| `chime-accepted.wav` | `784 (0.10s)` + 25 ms + `988 (0.10s)` + 25 ms + `1318 (0.22s)` | `0.18` (5898) | 0.470 s / 22560 / 90284 | `c6defeba18d3a9faee1a20d43097847b828dd07b7bed55c68a7925bc880fcd73` |
| `chime-followup.wav` | `880 (0.12s)` + 35 ms gap + `660 (0.18s)` (descending interval) | `0.18` (5898) | 0.335 s / 16080 / 64364 | `cfbac4e6b889598b34cde1e6d44e041cecc01c50c47ecca02780edf1510a83b9` |
| `chime-timeout.wav` | `660 (0.12s)` + 35 ms gap + `440 (0.20s)` (descending low tone) | `0.18` (5898) | 0.355 s / 17040 / 68204 | `a745d542405e7d9bee1636df1fffd3a5e8c93ea68b07b5f06e018f961724f2b5` |
| `chime-session.wav` | `660 (0.12s)` + 35 ms gap + `880 (0.18s)` — same melody as `chime-armed` at **quarter amplitude (-12.04 dB)** | `0.045` (1474) | 0.335 s / 16080 / 64364 | `c42004423217558a9abf9800bf0de9fa253f8c7aa94ddd6bc5fe255f90c3db5` |

We verified byte-for-byte equality between all five committed WAVs and pure sine synthesis from those note/amplitude tables (`tools/chimes/generate-hermes-chimes.py`) — confirming mathematically that they contain **only generated tones and no voice content**.

Regenerating all five chimes (pure Python standard library, no third-party packages):

```bash
# From repo root -> writes ./assets/*.wav (default output dir):
python3 tools/chimes/generate-hermes-chimes.py
# Or custom output directory (positional CLI arg):
python3 tools/chimes/generate-hermes-chimes.py /tmp/chimes-out
```

---

## 12. Testing, recording, logs and debugging on the speaker

### ALSA smoke tests (run on speaker as root)

Ensure `prepare-audio.sh` has run and `stop-wake.sh` has freed `hw:0,3` before recording manually:

```sh
# Record 6 seconds raw stereo S32_LE from PDM mic:
arecord -D hw:0,3 -f S32_LE -r 16000 -c 2 -d 6 /tmp/mic.wav
# Play a chime on the speaker output:
aplay -D hw:0,2 /data/hermes/chime-accepted.wav
# Inspect mixer controls:
amixer -c 0 sget 'pdm gain'
amixer -c 0 sget 'Audio In Source'
```

- `ask-hermes.sh [seconds]` (default 6): records a mono-testable stereo WAV, `POST`s it to `http://<server>:<http-port>/v1/audio/query` (`Content-Type: audio/wav`, `Authorization: Bearer <TOKEN>`, `curl -fsS --max-time 200`) and plays returned WAV on `hw:0,2`. If response body is empty (`204 No Content` when ASR hears nothing) prints `Speech was not recognized.` Uses PID-unique temp files and cleans them via `trap`. **Run `stop-wake.sh` first** if `stream-mic.sh` holds `hw:0,3`, and `start-wake.sh` afterwards.
- `record-wake-samples.sh <label> [count]` (count 1–20, default 3): stops wake stream (`trap` restores via `start-wake.sh` on any exit), plays quiet `chime-session.wav`, white LED, records 2 s stereo per sample into `/data/hermes/wake-enrollment/<label>/<label>-<i>.wav`. Labels restricted to `[A-Za-z0-9_-]` (use neutral labels like `speaker_a_kitchen`).
- `record-walkaround-30s.sh <label>`: stops wake stream (`trap` restores on exit), 5 s green LED preparation, then red LED for 30 s stereo recording into `/data/hermes/walkaround-<label>.wav`, then verifies exact byte size (`30 * rate * channels * bytes_per_sample + 44`; default `3,840,044` bytes). Labels neutral `[A-Za-z0-9_-]`. Recordings stay on speaker unless you explicitly fetch them with `ssh`/`cat` — never commit real voice recordings to a public repository.

### Status commands (on speaker)

```sh
/data/hermes/hermes-control-daemon.sh status      # daemon=running pid=... plus STATUS line
/data/hermes/hermes-control-armhf STATUS          # OK muted=0 mode=AUTO auto_target=40 inputs=1 display=CLOCK generation=...
/data/hermes/hermes-control-armhf PING            # OK pong
/data/hermes/volume-guard.sh status               # mode=... auto_target=... volume_up=... volume_down=...
/data/hermes/mute-guard.sh status                 # muted=... listener=...
/data/hermes/display-control.sh status            # STATUS + time_show=... + /tmp/hermes-display-state
sh /data/hermes/stock-services.sh status          # bind masks + stock service states
sh /data/hermes/night-guard.sh status             # night=... allowed=... override_until=... mode=off
sh /data/hermes/install-overlay.sh status         # stubs, .stock backup, wrapper marker, masks
```

### Start / stop / restart

```sh
# Stop streaming + TCP control (buttons/daemon keep running):
sh /data/hermes/stop-wake.sh

# Full runtime start (idempotent: stops stale loops first):
sh /data/hermes/start-wake.sh

# Restart the C++ control daemon itself (after updating binary or config):
sh /data/hermes/hermes-control-daemon.sh stop
sh /data/hermes/hermes-control-daemon.sh ensure
# Note: `ensure` alone returns early if an old daemon binary process is still alive,
# so use `stop` then `ensure` (or deploy.sh, which does this automatically).

# Restore stock clock immediately without audio:
/data/hermes/hermes-control-armhf DISPLAY CLOCK
# or compatibility wrapper:
/data/hermes/display-control.sh rollback
```

### Logs and common issues

| Log file | Content |
|---|---|
| `/tmp/hermes-control-daemon.log` | Daemon startup (`Hermes control daemon ready; inputs=1`), `Physical inputs opened`, mute/volume change lines, I2C error messages |
| `/tmp/hermes-display-ipc.log` | Output/stderr of `stock-display-net-armhf` and `stock-display-ipc-armhf` (`connect /tmp/12778: ...` here means `time_show` is not running or socket missing) |
| `/tmp/hermes-play.log` | Last playback worker output (`curl` HTTP errors such as `404`, `aplay` errors) |
| `/tmp/hermes-control-error.log` | Last stderr from `nc -l` on port `8767` (`Address already in use` → orphaned `nc` still running) |
| `/tmp/hermes-night-guard.log` | Night gate open/close transitions and action-button grant log lines |
| `/tmp/hermes-stream.log` | Output of `stream-mic.sh` when spawned by daemon unmute (contains `auto-volume-local` `AUTO local stats ...` lines every 2 s and `AUTO local target=...` on changes) |

Troubleshooting checklist:
1. **No voice response, wake PCM connected?** Check server log for `Wake microphone connected` and `Mic levels 10s: ch0 ... ch1 ...` (server side — see [SERVER.md](SERVER.md)). If ch0/ch1 stay at `0`/flatline `gate=100%` on server, check physical mute (`mute-guard.sh status`), stock `mute_service` grabbing PCM (`stock-services.sh status`, `cat /proc/asound/card0/pcm3c/sub0/status`), and `pdm gain` / `Audio In Source`.
2. **Clock stays HELLO or blank after reboot?** Clock unlock runs asynchronously over ~2 s after `beginClock()` (`2→3→6` at 1 s intervals + brightness 68). Ensure `time_show` is `running` (`getprop init.svc.time_show`) and `/tmp/12778` exists. Check `/tmp/hermes-display-ipc.log`. A historical research ioctl `0x40075316` (not used by our code) can blank the display — `display-segments-armhf` / daemon init sequence restores it (see [DISPLAY-AND-BUTTONS.md](DISPLAY-AND-BUTTONS.md)).
3. **Port 8767 not accepting commands while audio plays?** `PLAY`/`STATUS` are non-blocking by design — if `VOLUME_SET` hangs, check whether an old synchronous `CHIME`/`TIMEOUT` `aplay` is stuck (`ps`, `/tmp/hermes-play.log`) or a non-closing client is holding `nc` in `read`.
4. **Commands return exit code 2 from `hermes-control-armhf`:** `ERR ...` reply from daemon — read stdout text and compare with local command table in section 6.2 (glyph restrictions are common: unsupported letters such as `W` or `R` return `ERR unsupported glyph`).
5. **Speaker logs only, never real credentials:** token lives in `/data/hermes/token` (`0600`). Scripts never print the token.

---

## 13. Build, test and deploy from a PC

No prebuilt binaries are committed in this repository. All ARM binaries are built from `speaker/src/` and `speaker/helpers/` and are **statically linked**.

### 13.1 Why static linking

We inspected the previously used prebuilt `speaker/*-armhf` binaries with `file` and `readelf`:
- All were `ELF 32-bit LSB executable, ARM, EABI5 ... statically linked` with **no `PT_INTERP` segment** and **no dynamic section / `DT_NEEDED` entries**.
- The speaker's rootfs mixes Android/bionic system binaries, `/etc/ld.so.preload` (`libc_stubs.so` overrides) and a separate `glibc` bridge. A dynamically linked glibc binary would depend on a matching `ld-linux-armhf.so.3` loader path and libc symbol versions on the device.
- Our C and C++ programs use only POSIX files, `AF_UNIX` sockets, `ioctl` (`I2C_SMBUS`, `I2C_SLAVE_FORCE`), `poll`, `fork`/`execv` and `libstdc++` math/algorithm routines — **no `dlopen` and no glibc NSS resolver calls** (no `getaddrinfo`/`getpw*` in C/C++; network connections are opened by `nc`/`curl` shell tools or `AF_UNIX` sockets). Therefore `-static` links cleanly with **zero linker warnings** and runs identically on the speaker and directly under `qemu-arm-static` without needing `-L` library paths.

### 13.2 Cross-build on Debian/Ubuntu (native cross toolchain)

On a Debian/Ubuntu host (x86_64):

```bash
sudo apt-get update
sudo apt-get install -y gcc-arm-linux-gnueabihf g++-arm-linux-gnueabihf \
  libc6-dev-armhf-cross binutils-arm-linux-gnueabihf file

# From repository root (default output speaker/build/armhf, gitignored):
bash speaker/build-armhf.sh

# Or custom output directory outside the repo:
BUILD_DIR=/tmp/hermes-build-armhf bash speaker/build-armhf.sh
# Equivalent CLI flag:
bash speaker/build-armhf.sh --build-dir /tmp/hermes-build-armhf
```

`build-armhf.sh` compiles every source directly to its final binary (no intermediate `.o` files), with:
- C: `-std=gnu11 -O2 -Wall -Wextra -Werror -Wno-psabi -static` via `${CC:-arm-linux-gnueabihf-gcc}`
- C++: `-std=gnu++17 -O2 -Wall -Wextra -Werror -Wno-psabi -static -pthread` via `${CXX:-arm-linux-gnueabihf-g++}` (`-Wno-psabi` only silences GCC's informational ARM AAPCS note about `std::sort` vector iterators; our binaries never share STL objects between processes).

Built binaries in `$BUILD_DIR`:
`hermes-control-armhf`, `auto-volume-local-armhf`, `display-segments-armhf`, `input-key-listener-armhf`, `hermes-noop_idle`, `hermes-noop_exit0`, `stock-display-net-armhf`, `stock-display-ipc-armhf`, `display-write4-armhf`, `is31fl3236-dump-armhf`, `input-event-logger-armhf` — plus cross-compiled tests in `$BUILD_DIR/tests/` (`test_auto_volume_local`, `test_control_protocol`; skip tests with `--no-tests`).

The script verifies `arm-linux-gnueabihf-readelf` (or `readelf`) finds **no `INTERP` segment** in any built binary.

### 13.3 Cross-build in Docker on any PC (no cross toolchain installed on host)

`l05g-armhf-tools` used during project verification is a **local-only** Docker image built from `debian:trixie` with apt packages (not published). Anyone with Docker can reproduce an equivalent build using a **public** `debian:trixie` base image and apt packages — nothing private required:

```bash
# Run from repository root on your PC:
docker run --rm -v "$PWD":/work -w /work debian:trixie bash -c '
  set -e
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
    gcc-arm-linux-gnueabihf g++-arm-linux-gnueabihf libc6-dev-armhf-cross \
    binutils-arm-linux-gnueabihf file >/dev/null
  BUILD_DIR=/work/speaker/build/armhf bash speaker/build-armhf.sh
'
```

This writes to the gitignored `speaker/build/armhf/` (so `deploy.sh` finds it by default). Or pass `BUILD_DIR=/tmp/...` (and mount that path into the container) to build outside the tree.

Cross-compiled tests also run under QEMU (`qemu-user-static` package in the same public Debian image; `-L` is not needed because binaries are static):

```bash
docker run --rm -v "$PWD":/work -w /work debian:trixie bash -c '
  set -e
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
    gcc-arm-linux-gnueabihf g++-arm-linux-gnueabihf libc6-dev-armhf-cross qemu-user-static >/dev/null
  BUILD_DIR=/tmp/armhf bash speaker/build-armhf.sh >/dev/null
  qemu-arm-static /tmp/armhf/tests/test_auto_volume_local
  qemu-arm-static /tmp/armhf/tests/test_control_protocol
'
```

### 13.4 Native x86_64 tests on PC

```bash
# Needs g++ (C++17), gcc, python3, coreutils:
bash speaker/test-native.sh
```

`test-native.sh` builds into an auto-cleaned `mktemp` directory in `/tmp` (never leaves binaries in `speaker/`) and runs:
1. `tests/test_auto_volume_local.cpp` — estimator logic (quiet/loud/dBFS mapping, step limits, hysteresis, dead-line/DC/TTS rejection, calibration validation) + leftover/fragmented byte-stream regression tests.
2. `tests/test_control_protocol.cpp` — pure protocol parser, glyph table, mask packing, exact `ERR` strings.
3. Full native `auto-volume-local` binary passthrough and EOF test (irregular pipe chunks, byte-identical stdout).
4. Native `noop_exit0` / `noop_idle` behavior checks (`noop_exit0` returns 0; `noop_idle` ignores SIGTERM, dies on SIGKILL).
5. `tests/test_night_guard.sh` — night policy (`off` default 24/7, `schedule` windows overnight and same-day, override grants, expiry boundary, invalid config rejection), run under both `sh` and `bash`.
6. `tests/test_control_command.sh` — mocked TCP 8767 handler: token auth, LED/chime/display commands, mute/volume/display CLI forwarding, glob safety, `PLAY`/`STATUS` exact URL (no `.wav`), Bearer header, callback lines to 8768, 3-attempt retry then `ERROR`, path traversal rejection.
7. `tests/test_deploy.sh` — `deploy.sh --dry-run` tripwire test (proves zero `ssh`/`scp` calls), validation failures, `deploy-remote.sh` sandbox tests (atomic install, backups, config/token preservation, permissions, `start-wake.sh` restart, path safety) and, when ARM cross binaries are found in `BUILD_DIR` or `speaker/build/armhf/`, full end-to-end `deploy.sh` run against a fake local `ssh` (zero network). To include that last E2E step explicitly, pass `BUILD_DIR=/path/to/armhf/build bash speaker/test-native.sh`.

### 13.5 SSH requirements on the speaker

The speaker runs Dropbear over SSH on port **2222** (set up by the unlocking/SSH procedure in [UNLOCKING.md](UNLOCKING.md)):
- Dropbear on L05G has **no `sftp-server`**, so modern OpenSSH `scp` (which defaults to SFTP) fails; legacy `scp -O` is required if copying manually. `deploy.sh` avoids `scp` completely and streams each file over `ssh ... "cat > ..."`, requiring only an `ssh` client on the PC and `cat`/`sh`/`mv`/`chmod` on the speaker.
- Dropbear 2016.74 builds on L05G do **not** support `ssh-ed25519` host/user keys. `ecdsa-sha2-nistp256` (`ssh-keygen -t ecdsa`) works out of the box; RSA (`ssh-rsa`) works only with SHA-1 signatures, which OpenSSH ≥ 8.8 disables by default (`-o PubkeyAcceptedAlgorithms=+ssh-rsa` needed for RSA client keys).
- The speaker's preloaded `libc_stubs.so` makes `getpwnam("root")` report home directory `/`, so Dropbear looks for `/.ssh/authorized_keys` (rootfs RAM — must be re-created at boot from a persistent copy such as `/data/ssh/authorized_keys` by `/data/ssh/start_ssh.sh`, handled in [UNLOCKING.md](UNLOCKING.md)).
- Host key checking and keys are respected from your normal `~/.ssh/config` (for example a `Host <SPEAKER_IP>` block with `Port 2222` and `IdentityFile ~/.ssh/l05g_ecdsa`, or pass `--ssh-port`).

### 13.6 Deploying with `speaker/deploy.sh`

```bash
# Preview (never invokes ssh or touches network):
bash speaker/deploy.sh --host <SPEAKER_IP> --dry-run

# Deploy cross-built binaries + scripts + chimes, then restart via start-wake.sh:
bash speaker/deploy.sh --host <SPEAKER_IP> --ssh-port 2222 --build-dir speaker/build/armhf

# Or via environment variables:
HERMES_SSH_HOST=<SPEAKER_IP> HERMES_SSH_PORT=2222 bash speaker/deploy.sh
```

Options and environment variables:
- `--host` / `HERMES_SSH_HOST` (required; `user@host` also accepted)
- `--ssh-port` / `HERMES_SSH_PORT` (default `2222`), `--ssh-user` / `HERMES_SSH_USER` (default `root`)
- `--build-dir` / `BUILD_DIR` (default `speaker/build/armhf`), `--assets-dir` (default `assets/`)
- `--no-restart` (install files only; skip stopping old loops and skip `start-wake.sh`)
- `--remote-base` / `HERMES_REMOTE_BASE` (default `/data/hermes`, mainly for testing) and `--stub-dir` / `HERMES_STUB_BIN_DIR` (default `/usr/bin`)
- `--dry-run` (prints full plan and exact commands; performs **zero** network calls; still validates local files exist and exits non-zero if any required input is missing)

What a real deploy does in order:

1. **Local preflight (before touching network):** verifies all 20 shell scripts, `hermes-speaker.conf.example`, 11 binaries, and all 5 WAVs exist and are non-empty; verifies via `file` that each binary is `ELF 32-bit ... ARM`; validates host/port/path formats.
2. **Create staging dir** on speaker: `/data/hermes/.new-<pid>` (same UBIFS filesystem as `/data/hermes` — crucial so `mv` is atomic `rename(2)`, never cross-filesystem copy that could hit `ETXTBSY` on running binaries).
3. **Upload** all files into the staging dir via `ssh -p <port> ... "cat > '<stage>/<name>'" < localfile` (uses `ConnectTimeout=10`; on failure cleans staging dir and aborts before touching live files).
4. **Run remote installer** (`deploy-remote.sh` streamed via `ssh ... sh -s -- ...`):
   - Stops old `stop-wake.sh`, old `hermes-control-daemon.sh stop` and old night schedule daemon (unless `--no-restart`), so new binaries and new scripts actually get exec'd after restart.
   - For each staged file, if a file with that name already exists in `/data/hermes`, copies the old version into `/data/hermes/.bak-<YYYYMMDD-HHMMSS>/` first (on demand, tiny backups only — never `token`, config or recordings), then `mv -f` renames the staged file into place.
   - Sets modes on device: `*.sh` → `0700`, ELF binaries → `0755`, chime `.wav` → `0644`, `hermes-speaker.conf.example` → `0600`, `chown 0:0` when root.
   - Installs `/usr/bin/hermes-noop_idle` and `/usr/bin/hermes-noop_exit0` atomically (`cp` to `.new.$$` → `chmod 0755` → `chown 0:0` → `mv`) so existing `pause()` stubs never cause `ETXTBSY` and stubs are `0755 root:root`.
   - Creates `/data/hermes/hermes-speaker.conf` from `.example` **only if it does not already exist** (prints a reminder to edit `HERMES_SERVER_IP`).
   - Sets `chmod 600` on existing `/data/hermes/token` (never creates a token if missing — prints a warning instead).
   - Removes now-empty staging dir, runs `sync`, and (unless `--no-restart`) runs `sh /data/hermes/start-wake.sh` (which brings up `hermes-control-daemon.sh ensure` with the new binary, re-applies audio prep and starts fresh loops).

**First-time setup on a new speaker after `deploy.sh`:**
1. Set `HERMES_SERVER_IP` in `/data/hermes/hermes-speaker.conf`:
   ```sh
   ssh -p 2222 root@<SPEAKER_IP> "sed -i 's/^HERMES_SERVER_IP=.*/HERMES_SERVER_IP=\"<SERVER_IP>\"/' /data/hermes/hermes-speaker.conf"
   ```
   (Or edit via your preferred editor over SSH.)
2. Create `/data/hermes/token` containing the exact shared token used by the server bridge (`chmod 600 /data/hermes/token`).
3. Install persistent stock masks and early-boot wrapper, then reboot once:
   ```sh
   ssh -p 2222 root@<SPEAKER_IP> 'sh /data/hermes/install-overlay.sh apply && reboot'
   ```
4. After reboot, verify with `ssh -p 2222 root@<SPEAKER_IP> '/data/hermes/start-wake.sh'` only if boot hook isn't installed yet — with `insert_modules.sh` calling `start-wake.sh` (see [UNLOCKING.md](UNLOCKING.md)), check processes and logs:
   ```sh
   ssh -p 2222 root@<SPEAKER_IP> '/data/hermes/hermes-control-armhf STATUS; sh /data/hermes/stock-services.sh status'
   curl http://<SERVER_IP>:8765/healthz
   ```

`deploy.sh` and `install-overlay.sh` **never** write `/boot`, raw flash `/dev/mtd*` devices, `boot` ramdisk `/init.rc`, squashfs partitions, U-Boot environment (`saveenv`/`fw_setenv`), or copy proprietary Xiaomi binaries off the device.
