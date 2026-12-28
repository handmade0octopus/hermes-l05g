# Music playback and separate music / voice volume arbitration

This guide covers the **music streaming + volume arbitration** subsystem that runs
alongside the voice bridge:

- on the speaker (`speaker/`): C++ DAC arbitration in `hermes-control-daemon.cpp` plus
  the tokenized music control scripts (`music-loop.sh`, `music-control.sh`,
  `music-voice.sh`, `music-deferred-check.sh`, `music-stream-run.sh`) and music hooks
  in `control-command.sh` and `start-wake.sh`;
- on the server (`server/`): `music_server.py` (optional music streaming and volume
  HTTP service), `music.py` (CLI) and `GET /api/volumes` / `POST /api/volume` on the
  bridge HTTP server (proxies to `music_server.py`).

**Everything here is local on your LAN and token-protected.** Wake-word detection,
ASR and TTS do **not** depend on `music_server.py` — you can run the voice bridge
without ever enabling music streaming. If you do enable music, the C++ daemon keeps
music volume and voice volume cleanly separated on one physical amplifier.

---

## 1. Why arbitration is needed (one DAC register, two volumes)

On L05G the physical output level of `hw:0,2` is **one single register** on the
TAS5805 amplifier: `DIG_VOL_CTL` at I2C address `0x2c` register `0x4C`
(`0x30` = 0 dB, 1 LSB = -0.5 dB, `0xFF` = digital mute). `amixer Master` is a fake OEM
softvol with a `null` slave and does not change the hardware gain.

Because there is only **one** physical register, you cannot give music and voice two
different DAC levels at the exact same instant. Instead, the C++ control daemon
(`hermes-control-armhf`) **arbitrates** the register by active source:

| Active state (`source=`) | Condition | DAC `0x4C` level used | AUTO local estimator |
|---|---|---|---|
| `VOICE` | `voice=1` (chime / ARMED command capture / `BUSY` thinking / `PLAY` TTS active) | **Latched voice level** (`voiceDacLevel`, captured at first `VOICE START` of the voice phase) | **Blocked** from driving DAC and does not count music/voice output as room background |
| `MUSIC` | `voice=0`, `music_active=1` | `music-volume` file (default **20**, safe quiet start) | **Blocked** from driving DAC and window reset |
| `IDLE` | `voice=0`, `music_active=0` | Voice level (`AUTO` target if `volume-state` is `AUTO`, otherwise `manual-volume`) | Allowed in `IDLE` (when `volume-state` is `AUTO` and not muted and display is `CLOCK`) |

Three properties protect you in daily use:

1. **Separate persistent settings.** `music-volume` lives in `/data/hermes/music-volume`
   and is written **only** by music commands (`MUSIC START [<v>]`, `MUSIC SET/UP/DOWN`).
   Voice `volume-state` and `manual-volume` are never written by music playback, and
   music commands never overwrite them.
2. **No loud radio surprise on a fresh start.** Starting music from `state="stopped"`
   via `music_server.py` sends `START 20` to the speaker (`START` with no argument
   keeps the remembered `music-volume`, which defaults to 20 ≈ -40 dB).
3. **Music never overlaps chimes/TTS on `hw:0,2`, and stale events cannot unpause over a
   newer voice phase.** `music-voice.sh pause` stops music locally on the speaker first
   (~50 ms, freeing ALSA `hw:0,2` for `aplay` of chimes/TTS) and calls `VOICE START` in
   the daemon. `VOICE START` increments `voice_gen` and latches the voice DAC level
   **once** for the whole uninterrupted voice phase, so the level does not bounce
   between chime and speech. `music-voice.sh resume <gen>` calls `VOICE END <gen>`,
   which is **ignored** by the daemon if `<gen>` is stale (an older `PLAY` worker
   finishing late cannot end a newer chime). Independently, `control-command.sh`
   guards `PLAY` workers with `WTOKEN` before releasing voice or touching
   `hermes-play-worker.pid` and cleans its temp WAV on exit.

---

## 2. Components and ports

| Port | Where it listens | Direction | What it is | Protection |
|---|---|---|---|---|
| TCP `8767` (`HERMES_CONTROL_PORT`) | Speaker | Server → Speaker | `control-command.sh` (voice/LED/display, `VOLUME_*`, `MUSIC_VOLUME_*`, `PLAY`/`STATUS` result fetch, `VOLUME_GET`) | Token first line; `control-loop.sh` `nc -l -e` loop |
| TCP `8768` (`HERMES_CALLBACK_PORT`) | Server bridge | Speaker → Server bridge | Playback completion callbacks (`<TOKEN> PLAY`, `<TOKEN> STATUS`, `<TOKEN> ERROR`) | Token + peer IP match (`HERMES_SPEAKER_IP`) |
| HTTP `8765` (`HERMES_BRIDGE_HTTP_PORT`) | Server bridge | Speaker / tools → Bridge | `/healthz`, `/v1/audio/result/<id>`, `/v1/audio/say`, `/v1/audio/query`, plus `/api/volumes` & `/api/volume` proxy | Bearer token on all except `/healthz` |
| TCP `8766` (`HERMES_BRIDGE_PCM_PORT`) | Server bridge | Speaker → Bridge | Mic PCM stream (`stream-mic.sh` → local `auto-volume-local-armhf` tap → `nc`) | Token first line + peer IP check |
| TCP `HERMES_MUSIC_CTRL_PORT` (default **8770**) | Speaker | Server (`music_server.py`) / tools → Speaker | `music-control.sh` via `music-loop.sh` (`nc -l -p ... -e`) | Token first line |
| TCP `HERMES_MUSIC_STREAM_PORT` (default **8794**) | Server music service | Speaker → Server | `music-stream-run.sh` (`nc <server> 8794 \| aplay ...`) receives raw 48 kHz stereo S16 PCM | **Source-IP allowlist** = `HERMES_SPEAKER_IP` (loopback only if unset) |
| HTTP `HERMES_MUSIC_HTTP_PORT` (default **8795**) | Server music service | Bridge / `music.py` / speaker `music-voice.sh` → Server | `music_server.py` REST API (`/api/volumes`, `/api/volume`, playback control, `/api/voice/pause` & `/api/voice/resume`) | **Bearer token on every route** (`secrets.compare_digest`) |

### One shared token (important)

By default the bridge, music service and speaker all use the **same token**:

- Bridge on server creates `<state_dir>/token` (`0600`, state dir `0700`) via
  `bridge_config.read_or_create_token()` unless `HERMES_SPEAKER_TOKEN` or
  `HERMES_SPEAKER_TOKEN_FILE` is set.
- Music service on server resolves its token in this order: `HERMES_MUSIC_TOKEN` env →
  `HERMES_MUSIC_TOKEN_FILE` file → `bridge_config.read_or_create_token(create=True)`
  (i.e. the same `<state_dir>/token` when `HERMES_SPEAKER_STATE_DIR` matches — which the
  `hermes-music.service` unit rendered by `install-service.sh` sets automatically).
- Speaker scripts read `HERMES_TOKEN_FILE` (`/data/hermes/token`).

**So copy the server token to the speaker once** (exact command in
[`SERVER.md`](SERVER.md)):

```bash
# On your server (adjust path if you set HERMES_SPEAKER_TOKEN_FILE):
TOKEN_FILE="${HERMES_SPEAKER_TOKEN_FILE:-$HOME/.local/share/hermes-l05g/token}"
ssh -p 2222 root@<SPEAKER_IP> \
  'cat > /data/hermes/token.new && chmod 600 /data/hermes/token.new && mv /data/hermes/token.new /data/hermes/token' < "$TOKEN_FILE"
```

Never put the token file in git, never print it in logs, and never expose ports
`8765–8768`, `8770`, `8794` or `8795` on a router/WAN.

---

## 3. Deferred start: asking for music while Hermes is speaking

If you (or an automation) request music while `voice=1` on the speaker (for example
during `CHIME1`/`CHIME2`/`BUSY` or while a reply is playing), `hw:0,2` is owned by voice
and music cannot start immediately without interrupting speech. Both sides handle
that case explicitly and idempotently:

1. `music-control.sh START` calls daemon `MUSIC START` (so `music_active=1` in the
   daemon), sees `voice=1` in daemon `STATUS`, writes the atomic marker
   `$HERMES_TMP_DIR/hermes-music-deferred` and replies `ok deferred voice=1 volume=<v>`
   without launching `music-stream-run.sh`.
2. **`VOICE_STOP` (voice-pause from `music_server.py`)** pauses the stream
   (`stop_music` locally) but **does not** clear `music_active` in the daemon and does
   **not** clear the deferred marker. **User `STOP`** clears both `music_active` and
   the deferred marker — a stopped track never "resurrects" after voice ends.
3. When voice ends, music starts as soon as daemon `voice=0` and `music_active=1` and
   the deferred marker exists:
   - `music-voice.sh resume` runs the local `DEFER_START` path (via
     `music-deferred-check.sh`) **before** even calling server HTTP
     `/api/voice/resume` — so music resumes locally **even if the server's music HTTP
     service is unreachable**.
   - A singleton background watcher spawned at deferred `START` also checks about
     once a second and triggers `DEFER_START` (and exits once the marker is gone or
     after a timeout). `music-loop.sh` on disk includes the supervisor for future starts.
   - Every `DEFER_START` acquires an **atomic `mkdir` lock**
     (`hermes-music-start.lock`, stale-owner reclaim, bounded ~0.6 s wait, `trap ... 0`
     cleanup + explicit `release`/`exit 0` for busybox `ash`) and re-checks marker +
     `voice=0` + `music_active=1` + stream-not-already-running **inside** the lock. A
     `START` storm or simultaneous `music-voice.sh resume` + HTTP `/api/voice/resume`
     starts **exactly one** `music-stream-run.sh` / `aplay` instance.
4. On the server, `music_server.py` tracks `deferred_start` separately from user/voice
   `paused_by_voice` (`_note_start_response`) and its worker loop retries
   `speaker_cmd("START")` at most once every `HERMES_MUSIC_DEFERRED_RETRY_SECONDS`
   (default `2.0 s`, tracked by `self.deferred_retry_interval`) whenever
   `state == "playing"` and `client_sock is None` and `not paused_by_voice` — guarded by
   `session_id`/`generation` so a retry never fires after `stop()`.

---

## 4. Speaker-side configuration and deployment

### Deploying the scripts

`speaker/deploy.sh` (and `deploy-remote.sh`) includes all five `music-*.sh` scripts in
its script list and installs them executable. `deploy.sh` **never overwrites** your
on-device `hermes-speaker.conf` or `token`. `install-overlay.sh apply` also ensures
deployed `music-*.sh` are mode `0755`.

### Configuration variables (`hermes-env.sh` / `/data/hermes/hermes-speaker.conf`)

`hermes-env.sh` sources `/data/hermes/hermes-speaker.conf` and supplies defaults for
every music variable, so **an existing `hermes-speaker.conf` from an earlier install
works without editing** (defaults apply unless you add the variable to the file). Add
non-default overrides to `/data/hermes/hermes-speaker.conf`:

| Variable | Default | Meaning |
|---|---|---|
| `HERMES_MUSIC_ENABLED` | `"1"` | `1` = `start-wake.sh` starts the `music-loop.sh` listener (idempotently); `0` = do not auto-start music listener |
| `HERMES_MUSIC_CTRL_PORT` | `"8770"` | Speaker TCP port for `music-control.sh` (validated numeric 1..65535 by `music-loop.sh`) |
| `HERMES_MUSIC_STREAM_PORT` | `"8794"` | Server TCP PCM port that `music-stream-run.sh` connects to |
| `HERMES_MUSIC_HTTP_PORT` | `"8795"` | Server HTTP port used by `music-voice.sh` for `/api/voice/pause` and `/api/voice/resume` |
| `HERMES_SERVER_IP` | *(must be set)* | Server IP/hostname (from `hermes-speaker.conf`) — used by `music-stream-run.sh` and `music-voice.sh`; never hardcoded in scripts |
| `HERMES_TMP_DIR` | `/tmp` | Temp dir for `hermes-audio-source`, `hermes-music-active`, `hermes-music-deferred`, locks and PID/PGID files |
| `HERMES_BUSYBOX` | `/sbin/busybox` | Busybox binary used for `nc`, `ps` and `mv -f` |

Physical volume `+` / `−` buttons follow the active source (via C++ daemon):
- while music is audible (`MUSIC`), `+`/`−` and button steps change **`music-volume`**
  (in steps of 10 without touching voice settings or `AUTO` latch semantics);
- outside audible music they adjust voice volume / `AUTO` on the voice dial.

### C++ daemon protocol additions (`hermes-control-armhf` / AF_UNIX socket)

All requests are single-line text on the local socket (client binary
`hermes-control-armhf <ARGS...>`):

- `VOICE START` (alias `VOICE BEGIN`) — enters `VOICE` state, increments `voice_gen`,
  latches `voiceDacLevel` once per voice phase, applies voice DAC.
- `VOICE END [<gen>]` (alias `VOICE STOP`) — exits `VOICE` unless `<gen>` is supplied
  and differs from current `voice_gen` (stale `END` returns current `STATUS` unchanged).
  Without `<gen>` ends voice unconditionally (used by explicit user state hooks).
- `VOICE` / `VOICE STATUS` / `VOICE GET` — returns `STATUS`.
- `MUSIC START [<vol>]` — sets `musicActive=true`, optional `0..100` saves `music-volume`;
  applies arbitrated volume (voice DAC if `voice=1`).
- `MUSIC STOP` (alias `MUSIC OFF`) — `musicActive=false`, applies arbitrated volume.
- `MUSIC SET <vol>`, `MUSIC UP`, `MUSIC DOWN` (±10 on `music-volume`) — never write
  `manual-volume` or `volume-state`.
- `MUSIC` / `MUSIC STATUS` / `MUSIC GET` — returns `STATUS`.
- `VOLUME CANDIDATE <n>` / `VOLUME AUTO <n>` — updates `hermes-auto-volume-target`
  (snapped to 10) and applies to DAC only when `autoMode() && !voiceActive && !musicActive`.
- `VOLUME SET <n|AUTO>` — sets voice volume (`snapStep10` on numeric), keeps voice
  latch coherent; never touches `music-volume` or steals DAC from music.

`STATUS` is one space-separated line preserving all pre-existing public fields and
appending arbitration fields:

```text
OK muted=<0|1> mode=<AUTO|n> auto_target=<n> inputs=<0|1> display=<...> generation=<n> source=<IDLE|MUSIC|VOICE> music_active=<0|1> voice=<0|1> music_volume=<n> voice_volume=<n> manual_volume=<n> voice_mode=<AUTO|MANUAL> voice_gen=<uint> dac=<0..100>
```

`control-command.sh` on TCP 8767 also accepts `VOLUME_GET` (returns daemon `STATUS`),
`MUSIC_VOLUME_SET <n>`, `MUSIC_VOLUME_UP` and `MUSIC_VOLUME_DOWN`.

---

## 5. `music_server.py` HTTP API (port `8795` by default)

**Every route requires `Authorization: Bearer <token>` — including `GET /healthz` and
unknown paths.** Missing/wrong token returns `401` JSON `{"ok": false, "error": "unauthorized"}`
before reading the body or touching the speaker. Token comparison uses
`secrets.compare_digest`. Request bodies are capped at 64 KiB (`413` above).
`/api/volume` and `/api/play` return `400` on missing, malformed or non-object JSON.

| Method | Path(s) | Success (200) | Error codes |
|---|---|---|---|
| GET | `/healthz` | `{"ok": true}` | 401 |
| GET | `/status`, `/api/status`, `/api/music/status` | `status()` JSON (`state`, `track`, `queue_length`, `queue_titles`, `paused_by_voice`, `deferred_start`, `speaker_client_connected`, `last_error`, `ok`, ...) | 401 |
| POST | `/api/status`, `/api/music/status` | same as GET status (empty or `{}` body OK) | 400, 401, 413 |
| GET | `/api/volumes`, `/api/volume` | Volume state JSON (read-only — never changes volume); on offline speaker returns HTTP 200 with `speaker_online: false` and last-known values + `warning` | 401 |
| POST | `/api/volume` | Set music or voice volume (`target` + `value` or `action`) | 400 invalid, 401, 413, 503 speaker offline |
| POST | `/api/play`, `/api/music/play` | Start playback: JSON `{"source": "youtube"\|"radio"\|"url"\|"auto", "query": "...", "count": 5}` (`source` default `youtube`, `count` default `5`) | 400 validation, 401, 413, 500 stream resolve failure |
| POST | `/api/stop`, `/api/music/stop` | `stop()` — user stop (clears deferred state and daemon `music_active`) | 400, 401, 413 |
| POST | `/api/pause`, `/api/music/pause` | `pause()` — user pause (hard `STOP` to speaker) | 400, 401, 413 |
| POST | `/api/resume`, `/api/music/resume` | `resume()` — resume previous queue | 400 if queue empty, 401, 413 |
| POST | `/api/next` / `/api/prev` | `skip(1)` / `skip(-1)` | 400 empty queue, 401, 413 |
| POST | `/api/skip`, `/api/music/skip` | `skip(delta)` (`delta` int in JSON, default `1`) | 400, 401, 413 |
| POST | `/api/voice/pause` | `voice_pause()` — called by speaker `music-voice.sh pause` (sends `VOICE_STOP` keeping session) | 400, 401, 413 |
| POST | `/api/voice/resume` | `voice_resume()` — called by speaker `music-voice.sh resume` (starts/resumes deferred or voice-paused music) | 400, 401, 413 |

Unknown routes after successful auth return `404` JSON `{"ok": false, "error": "not found"}`.

### `POST /api/volume` rules (music vs voice isolation)

Body JSON: `{"target": "music"|"voice", "value": ...}` or
`{"target": ..., "action": "up"|"down"|"status"|"auto"}`.

- `value` must be a strict `int` in `0..100`: booleans, floats, numeric strings like
  `"20"` and out-of-range numbers are rejected with `400` and **zero** speaker commands
  sent. For `target: "voice"`, `"value": "auto"` is also accepted.
- `action: "auto"` is valid **only** for `target: "voice"` (`VVOL AUTO`). `action:
  "status"` is read-only.
- Music targets always send `MVOL SET n` / `MVOL UP` / `MVOL DOWN` to `music-control.sh`
  (daemon `MUSIC ...`), so they only touch `music-volume`. Voice targets send
  `VVOL SET n` / `VVOL UP` / `VVOL DOWN` / `VVOL AUTO` (daemon `VOLUME ...`). Neither
  ever writes the other's settings file.
- Mutating commands on an offline speaker or `ERR`/`error:` reply return HTTP `503`
  JSON (`"error"` mentions `"offline"`/failure). Successful responses include
  `ok`, `speaker_online`, `source`, `music_volume`, `voice_volume`, `voice_mode`,
  `manual_volume`, `auto_target`, `dac`, `volume_state`, `paused_by_voice`, etc.

### Bridge proxy on bridge HTTP (`8765`)

Once the bridge is running, you can also reach the volume API through the bridge's own
authenticated HTTP port without opening `8795` to other hosts:

- `GET /api/volumes` (Bearer = bridge token) → forwards to `GET $HERMES_MUSIC_HTTP_BASE/api/volumes`
  (default `http://127.0.0.1:8795`), forwarding the bridge Bearer token.
- `POST /api/volume` (Bearer = bridge token, JSON body) → forwards to
  `$HERMES_MUSIC_HTTP_BASE/api/volume` with the bridge Bearer token. Invalid JSON or
  body > 4 KiB → `400`/`413` at the bridge without contacting music service.

Both return `401` without bridge Bearer auth. If the music service itself is not
running (connection refused/timeout, ~4 s timeout), the bridge proxy returns **HTTP 503
JSON** `{"ok": false, "error": "music service unavailable"}` (or passes through music
service's own status/JSON when music service responds).

---

## 6. CLI: `music.py`

`server/music.py` is a stdlib-only CLI that talks to `music_server.py` over HTTP
(no speaker SSH needed). It uses `HERMES_MUSIC_HTTP_BASE` (default
`http://127.0.0.1:8795`) and resolves the token lazily via `HERMES_MUSIC_TOKEN` →
`HERMES_MUSIC_TOKEN_FILE` → `bridge_config.read_or_create_token(create=False)` (shared
bridge token; never creates a file on failure).

```bash
# List built-in Polish internet radio presets (names + URLs):
python3 server/music.py radios

# Play a radio preset by name or phonetic alias (e.g. "rmf", "trojka", "radio 357"):
python3 server/music.py play --source radio "radio 357"
python3 server/music.py radio "radio zet"            # shorthand

# Play a direct audio stream URL or YouTube search/video (requires yt-dlp for youtube):
python3 server/music.py url "https://example.org/stream.mp3"
python3 server/music.py yt "some artist some song" --count 5

# Transport controls:
python3 server/music.py status
python3 server/music.py pause
python3 server/music.py resume
python3 server/music.py next
python3 server/music.py prev
python3 server/music.py stop

# Music volume ONLY (never changes voice volume or manual-volume):
python3 server/music.py volume 25
python3 server/music.py volume up
python3 server/music.py volume status

# Print raw JSON instead of human-readable lines:
python3 server/music.py --json status
```

Exit code is `0` on success, non-zero on HTTP errors (`400`/`503`/etc. or network
failure) and `2` on invalid CLI arguments.

For **voice** volume control (`voice-volume` / `AUTO` / `speaker_volume.py`), you can
use `POST /api/volume` with `{"target":"voice", ...}` (via bridge `:8765` or music
service `:8795`), or the existing `server/speaker_volume.py` (tokenized TCP `8767`).

---

## 7. Installing and running on the server

### Requirements

- `music_server.py` and `music.py` themselves need only **Python 3.11+ stdlib** and
  local `bridge_config.py` (no extra pip packages beyond the bridge's own).
- For **music audio streaming** (`play`), install external **`ffmpeg`** on the server
  (`sudo apt install ffmpeg`) — used to decode streams into 48 kHz stereo S16 PCM piped
  to the speaker (`-f s16le -ar 48000 -ac 2`). Check its licence with `ffmpeg -L`.
- **`radio` presets and `url` direct streams need only `ffmpeg`** — they pass the
  stream URL straight to `ffmpeg` (no `yt-dlp`, no Node.js). With `source: "auto"`
  (CLI `music.py play` default), an `http(s)://` URL uses `url` directly and a known
  station name uses `radio`; only non-URL, non-radio queries fall through to `youtube`.
- Only for **`youtube` playback** (`source: "youtube"` or non-URL query under
  `source: "auto"`): install external **`yt-dlp`** (`HERMES_YTDLP_BIN` overrides path,
  default `yt-dlp` on `PATH`) **and Node.js**, because `music_server.py` invokes
  `yt-dlp` with `--js-runtimes node` (yt-dlp needs a JS runtime to solve current
  YouTube JS challenges). Put `node` on server `PATH` or set `HERMES_NODE_BIN_DIR` to
  its `bin` directory so `music_server.py` prepends it to `PATH` when invoking `yt-dlp`.
  - Licences: `yt-dlp` is **Unlicense**; `ffmpeg` is **LGPL/GPL depending on build**
    (external subprocesses, nothing bundled — see [`THIRD_PARTY.md`](../THIRD_PARTY.md)).
  - **Terms of service / copyright:** you are responsible for complying with the
    streaming platform's terms and local copyright law for sources you choose to play.

### systemd user unit (`install-service.sh --with-music-service`)

Render (dry-run prints to stdout, touches nothing) and install both units:

```bash
bash server/install-service.sh --speaker-ip <SPEAKER_IP> --kws-backend whisper_win \
  --kws-config /abs/path/to/deploy_config.json --with-music-service          # dry-run print

bash server/install-service.sh --speaker-ip <SPEAKER_IP> --kws-backend whisper_win \
  --kws-config /abs/path/to/deploy_config.json --with-music-service --apply

systemctl --user enable --now hermes-speaker-audio.service
systemctl --user enable --now hermes-music.service
```

The rendered `hermes-music.service` already contains `HERMES_SPEAKER_STATE_DIR` and
`HERMES_SPEAKER_IP`, so it **shares the bridge's token automatically**.

If `yt-dlp` or `ffmpeg` live in non-standard locations, add a user drop-in (or put
`Environment=` overrides via `systemctl --user edit hermes-music.service`):
```ini
[Service]
Environment=HERMES_YTDLP_BIN=/path/to/venv/bin/yt-dlp
Environment=HERMES_FFMPEG_BIN=/usr/bin/ffmpeg
Environment=HERMES_NODE_BIN_DIR=/usr/bin
Environment=HERMES_MUSIC_HOST=0.0.0.0
```

If the music HTTP service binds only on `127.0.0.1` (`Environment=HERMES_MUSIC_HOST=127.0.0.1`),
speaker `music-voice.sh` HTTP hooks to `<server>:8795` cannot reach it, **but local
speaker deferred/voice handling still works locally** — only the HTTP side notifications
are skipped (`curl` is non-fatal `--max-time 1`). For full speaker → music HTTP
notifications keep music HTTP reachable on the server LAN interface with Bearer token
and LAN firewall rules in place. Never bind without firewall/token on untrusted Wi-Fi.

### Bridge ↔ music environment variables

- `HERMES_MUSIC_HTTP_BASE` (bridge, default `http://127.0.0.1:8795`): base URL used by
  bridge proxy `/api/volumes` and `/api/volume`.
- `HERMES_SPEAKER_TOKEN_FILE` (bridge and music): path to token file shared with
  `/data/hermes/token` on speaker.

---

## 8. Local AUTO volume gate (`/tmp/hermes-audio-source`)

Two independent mechanisms keep AUTO volume from fighting music or speech:

1. **Local estimator gate (`auto-volume-local-armhf`):** reads `$HERMES_TMP_DIR/hermes-audio-source`
   (`IDLE` / `MUSIC` / `VOICE`) maintained by the C++ daemon on every arbitrated volume
   change. `audioSourceAllowsAuto` returns true only for `IDLE` (and for an empty
   file — backwards compatibility with an older daemon without the marker). When not
   in `IDLE`, `background` is false and the estimator window is reset so post-music
   background dB is not computed from music/speech. Its PCM counting uses the unified
   `StereoChannelAccumulator` (`pushSample()` for both leftover-completed and bulk
   frames), so unaligned pipe reads cannot stall the 3200-sample frame counter, and
   stdout PCM passthrough to `nc` remains bit-for-bit unchanged.
2. **Daemon candidate gate:** even if a `VOLUME CANDIDATE <n>` arrives, the daemon only
   applies it to DAC `0x4C` when `autoMode() && !voiceActive && !musicActive` (always
   writing `hermes-auto-volume-target` for status display).

---

## 9. Testing (offline, no hardware needed)

All tests run on a normal PC without a speaker, GPU or network access:

```bash
# C++ native tests (host g++): volume arbitration, auto-volume + source gate, shell scripts
bash speaker/test-native.sh

# Cross-compile static ARMv7 + run C++ tests under qemu-arm-static (Linux):
BUILD_DIR=/tmp/armhf-build bash speaker/build-armhf.sh
qemu-arm-static /tmp/armhf-build/tests/test_auto_volume_local
qemu-arm-static /tmp/armhf-build/tests/test_control_protocol
qemu-arm-static /tmp/armhf-build/tests/test_volume_arbitration

# Python tests (music HTTP API, deferred music state machine, installer, bridge proxy):
python -m pytest -q -p no:cacheprovider \
  server/tests/test_music_server.py \
  server/tests/test_music_deferred.py \
  server/tests/test_music_install_service.py
```

What is covered in mocks/sandboxes vs hardware:
- Covered by automated offline tests: DAC `0x4C` arbitration state machine and voice
  level latch, generation guards, persistence, AUTO locks, ragged-byte leftover
  boundary, source-file gate, deferred `START` under races (concurrent `DEFER_START`,
  HTTP `START` storms, `STOP` anti-resurrection), kill precision (never killing
  `arecord`, `control-loop.sh`, `.wav` chime/TTS playback or mic `nc`), HTTP auth on
  every music route, strict volume validation (zero speaker calls on invalid body),
  offline/503 behavior, PCM source-IP allowlist, bridge proxy pass-through and
  `install-service.sh` rendering/sandbox `--apply`.
- Cross-built ARM binaries were executed under QEMU; speaker scripts were executed in
  isolated mount/PID/network sandboxes with stubbed `aplay`/`nc` and fake-SSH deploys.
  They are also structured for on-speaker operation, but **always start with low music
  volume (20)** and verify on your own unit in a controlled environment.
