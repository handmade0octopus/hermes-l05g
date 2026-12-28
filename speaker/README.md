# Speaker-side software (`speaker/`)

All on-device runtime scripts, C/C++ daemons and helpers, build/test/deploy tools, and the
speaker configuration template live here. Chime WAVs live in [`../assets/`](../assets/)
and can be regenerated with [`../tools/chimes/generate-hermes-chimes.py`](../tools/chimes/generate-hermes-chimes.py).

**Full reference:** see [`docs/SPEAKER.md`](../docs/SPEAKER.md) (runtime, protocols, auto-volume,
build, deploy, logs, troubleshooting) and [`docs/DISPLAY-AND-BUTTONS.md`](../docs/DISPLAY-AND-BUTTONS.md)
(top RGB indicator, four-digit display, IS31FL3236, stock IPC and physical buttons).

Related documents:
- [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md) — end-to-end system architecture
- [`docs/UNLOCKING.md`](../docs/UNLOCKING.md) — root access via UART/overlay, SSH (port 2222) and overlay setup
- [`docs/UNLOCKING-WIFI.md`](../docs/UNLOCKING-WIFI.md) — Wi-Fi-only root without disassembly on build `1.52.272222` (key-only SSH on `2222`; coexists with `install-overlay.sh`)
- [`docs/SERVER.md`](../docs/SERVER.md) — PC/server bridge configuration
- [`docs/WAKE-WORDS.md`](../docs/WAKE-WORDS.md) — wake-word models and enrollment data pipeline

## Layout

- `src/` — main C/C++ sources (`hermes-control-daemon.cpp`, `auto-volume-local.cpp`,
  `display-segments.c`, `input-key-listener.c`, `noop_idle.c`, `noop_exit0.c`).
- `helpers/` — display and input diagnostic/protocol helpers (`stock-display-net.c`,
  `stock-display-ipc.c`, `display-write4.c`, `is31fl3236-dump.c`, `input-event-logger.c`).
- Root `*.sh` — on-device runtime scripts installed into `/data/hermes/` plus
  `install-overlay.sh` (idempotent stub + `/chrome/client_auth_indiv` hook installer).
- `hermes-speaker.conf.example` — configuration template (`HERMES_SERVER_IP`, ports, ALSA
  devices, mic channel/gain, night gate, music control/stream/HTTP ports, auto-volume calibration).

## Music playback and volume arbitration

The C++ daemon (`hermes-control-armhf`) is the single arbiter of the TAS5805 `0x4C` DAC register
and the active audio source (`/tmp/hermes-audio-source`, or `$HERMES_TMP_DIR/hermes-audio-source`):

- **Sources:** `VOICE` (chime / listening / TTS, `VOICE START` … `VOICE END [<gen>]`) takes priority
  over `MUSIC` (`MUSIC START [<vol>]` / `MUSIC STOP` / `MUSIC OFF`, audible when `music_active=1`
  and `voice=0`), which takes priority over `IDLE`.
- **Independent levels:** voice uses `volume-state` / `manual-volume` / `auto_target` (unchanged
  dial semantics `0..100` in steps of 10 plus `AUTO`); music uses its own persistent `music-volume`
  file (default safe level `20`, exact `0..100` via `MUSIC SET`, ±10 via `MUSIC UP`/`MUSIC DOWN`).
  Music commands never write `volume-state` or `manual-volume`, and `VOLUME SET` never writes `music-volume`.
- **Voice DAC latch and generations:** `VOICE START` latches `voiceDacLevel` once per uninterrupted
  voice phase and increments `voice_gen`. `VOICE END <gen>` ignores stale generations. Explicit
  `VOLUME SET` and `+`/`-` during voice update the latched voice DAC level.
- **Double AUTO lock:** `VOLUME CANDIDATE` / `VOLUME AUTO` only apply to `0x4C` when
  `autoMode() && !voiceActive && !musicActive`, and `auto-volume-local` only proposes candidates
  when `hermes-audio-source` is `IDLE` (or empty for backwards compatibility).

### Music control scripts

- `music-loop.sh` — listens on `HERMES_MUSIC_CTRL_PORT` (default `8770`) via `busybox nc -l -e music-control.sh`,
  plus a singleton deferred-music supervisor. Started as a singleton by `start-wake.sh` when
  `HERMES_MUSIC_ENABLED != "0"` and stopped by `stop-wake.sh`.
- `music-control.sh` — token-authenticated commands: `START [vol]`, `VOICE_STOP` (pause stream,
  keep session), `STOP` (user stop, clears deferred marker), `STATUS` (read-only), `VOLSTATUS`,
  `MVOL SET|UP|DOWN|GET <val>`, `VVOL SET|UP|DOWN|AUTO|GET <val>`, and internal `DEFER_START`.
- `music-stream-run.sh` — connects to `HERMES_SERVER_IP:HERMES_MUSIC_STREAM_PORT` (default `8794`)
  and plays raw `S16_LE` 48 kHz stereo PCM on `HERMES_ALSA_PLAYBACK_DEVICE`.
- `music-voice.sh` — `pause` / `resume [gen]` hooks called by `control-command.sh` around chimes
  and `PLAY`/`STATUS` speech; coordinates `VOICE START` / `VOICE END`, local stream stop,
  `music-deferred-check.sh` and non-fatal HTTP `/api/voice/pause` and `/api/voice/resume` on
  `HERMES_MUSIC_HTTP_PORT` (default `8795`).
- `music-deferred-check.sh` — one-shot check that asks `music-control.sh DEFER_START` to start a
  deferred `START` only once `voice=0` and `music_active=1`.

Extra `control-command.sh` commands on `HERMES_CONTROL_PORT` (`8767`): `VOLUME_GET`,
`MUSIC_VOLUME_SET <0..100>`, `MUSIC_VOLUME_UP`, `MUSIC_VOLUME_DOWN`.
- `build-armhf.sh` — cross-builds static ARMv7 hard-float binaries into `speaker/build/armhf/`
  (or `$BUILD_DIR` / `--build-dir`).
- `test-native.sh` — runs native x86_64 C++ and shell unit/integration tests in a temp dir.
- `deploy.sh` + `deploy-remote.sh` — safe SSH deployment with staging, per-file backups,
  config/token preservation and `--dry-run`.
- `tests/` — C++ unit tests and mocked shell tests.

## Quick start

```bash
# 1. Cross-build on Debian/Ubuntu (needs g++-arm-linux-gnueabihf) or in a Debian container.
bash speaker/build-armhf.sh

# 2. Run native unit tests on the PC.
bash speaker/test-native.sh

# 3. Configure on speaker after first deploy:
bash speaker/deploy.sh --host <SPEAKER_IP> --ssh-port 2222 --dry-run
bash speaker/deploy.sh --host <SPEAKER_IP> --ssh-port 2222
# Then edit /data/hermes/hermes-speaker.conf (HERMES_SERVER_IP) and create /data/hermes/token (0600).
```

Prebuilt binaries are intentionally **not** tracked in git (`speaker/.gitignore` ignores
`build/` and binary names); always build from source.
