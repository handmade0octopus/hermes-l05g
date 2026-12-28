# Server bridge (`server/`) — installation, configuration and tuning

The bridge runs on a PC / VM / server on the same LAN as the speaker. It listens
for microphone PCM from the speaker, detects wake words, runs speech-to-text,
forwards commands to a running **Hermes Agent** instance (gateway API or CLI),
synthesizes replies with TTS and serves WAV files back to the speaker.

See also: [`ARCHITECTURE.md`](ARCHITECTURE.md) (protocol and state machine),
[`WAKE-WORDS.md`](WAKE-WORDS.md) (KWS backends and thresholds),
[`SECURITY.md`](SECURITY.md) (threat model and hardening),
[`SPEAKER.md`](SPEAKER.md) (what runs on the speaker itself).

---

## 1. What runs where

| Role | Where | Notes |
|---|---|---|
| Microphone capture, LED ring, 4-digit display, buttons, playback | Speaker (`/data/hermes/...`) | ARMv7, static C/C++ binaries built from `speaker/` + BusyBox shell scripts |
| Wake-word detection (KWS), Whisper ASR, TTS synthesis, bridge HTTP/TCP servers | Bridge server (`server/speaker_audio_server.py`) | Python 3.11+ (tested on 3.13); NVIDIA GPU strongly recommended for Whisper `large-v3-turbo` |
| LLM reasoning, memory, skills, tools | Hermes Agent gateway (or `hermes` CLI fallback) | Bridge talks to gateway HTTP API (dedicated session) and falls back to `hermes chat` CLI |
| Optional spoken progress messages | `server/say.py` | Invoked by the agent itself in its terminal during long tool runs |

### Ports (defaults)

| Port | Host | Protocol | Auth / peer check |
|---|---|---|---|
| `8765` | Server | HTTP | `GET /healthz` unauthenticated (liveness/readiness text). Everything else requires `Authorization: Bearer <token>`. |
| `8766` | Server | Raw TCP (speaker → server) | First line = token (`\n` terminated, max 1024 B read); peer IP must match `HERMES_SPEAKER_IP` if set. Payload = 16 kHz S32_LE stereo PCM (2 channels interleaved, 8 bytes/frame). |
| `8767` | Speaker | Raw TCP (server → speaker) | One-shot BusyBox `nc` connections carrying `<token> <COMMAND> [ARG]\n`. No encryption — keep on trusted LAN. |
| `8768` | Server | Raw TCP (speaker → server) | `<token> PLAY\n`, `<token> STATUS\n` or `<token> ERROR\n` playback completion callbacks; peer IP checked against `HERMES_SPEAKER_IP`. |

---

## 2. Quick start (manual, foreground)

```bash
cd server
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# (`wilga` is for the recommended default TTS; you can omit it when using a `command`
# or `http` TTS backend — see docs/TTS.md.)
```

Download the **Polish "Hermes"** model (see the top-level `README.md` for the
Hugging Face link — replace `<HF_USER>` with the published model owner):

```bash
mkdir -p ~/models/hermes-wake-pl
hf download <HF_USER>/hermes-wake-pl hermes_win_linear_dyn.onnx deploy_config.json \
    --local-dir ~/models/hermes-wake-pl
```

The included `deploy_config.json` references `"onnx": "hermes_win_linear_dyn.onnx"`
relative to the config file directory and `whisper_model_path` =
`mobiuslabsgmbh/faster-whisper-large-v3-turbo` (downloaded automatically from HF on
first start).

Start the bridge with Polish wake word and English "Hey Hermes" alternative shown
below (replace `<SPEAKER_IP>` and `<SERVER_IP>`):

**Polish (`hermes`, GPU Whisper-encoder KWS + faster-whisper `large-v3-turbo` int8):**

```bash
export HERMES_SPEAKER_IP=<SPEAKER_IP>
export HERMES_SPEAKER_BIND=<SERVER_IP>          # or 0.0.0.0 on an isolated LAN
export HERMES_SPEAKER_KWS_BACKEND=whisper_win
export HERMES_SPEAKER_KWS_CONFIG=~/models/hermes-wake-pl/deploy_config.json
export HERMES_SPEAKER_ASR_PRESET=improved_prompt
# On CUDA without system cuDNN/cuBLAS, point to the pip-installed nvidia libs (see §4).
python speaker_audio_server.py
```

**English (`Hey Hermes`, CPU TFLite KWS via pyopen-wakeword — zero extra KWS VRAM):**

```bash
export HERMES_SPEAKER_IP=<SPEAKER_IP>
export HERMES_SPEAKER_BIND=<SERVER_IP>
export HERMES_SPEAKER_WAKE_LANGUAGE=en       # sets ASR language, wake-word regex and default voice
export HERMES_SPEAKER_TTS_LANG=en
export HERMES_SPEAKER_KWS_BACKEND=pyopen_wakeword
export HERMES_SPEAKER_KWS_THRESHOLD=0.6
export HERMES_SPEAKER_KWS_CONFIRM_FRAMES=3
# Uses bundled server/models/hey_hermes.tflite (Nous Research's model, MIT).
python speaker_audio_server.py
```

On first start the bridge generates a random token in
`$HERMES_SPEAKER_STATE_DIR/token` (mode `0600`, directory `0700` via umask `0077` in
`main()`). **The speaker needs the same token in `/data/hermes/token`** so its
`control-command.sh` and `stream-mic.sh` can authenticate:

```bash
# On the bridge server (prints token — do not paste it into public chats/issues):
cat "${HERMES_SPEAKER_STATE_DIR:-$HOME/.local/share/hermes-l05g}/token"

# Copy to speaker over SSH (speaker has no SFTP server; stream via ssh cat):
ssh -p 2222 root@<SPEAKER_IP> 'cat > /data/hermes/token.new && chmod 600 /data/hermes/token.new && mv /data/hermes/token.new /data/hermes/token' < token-file-path
```

Also put `<SERVER_IP>` into the speaker's `/data/hermes/hermes-speaker.conf` (see
`speaker/hermes-speaker.conf.example`), then restart listening on the speaker
(`/data/hermes/stop-wake.sh; /data/hermes/start-wake.sh`).

Check bridge health from the server:

```bash
curl -fsS http://127.0.0.1:8765/healthz   # prints "ok" (200), or "degraded: ..." (503)
```

For a quick dry check of what config your env resolves to (without loading Whisper
or TTS models), run:

```bash
python speaker_audio_server.py --check-config
```

---

## 3. systemd `--user` installation

`server/install-service.sh` renders `systemd/hermes-speaker-audio.service.in` with
real paths (including `LD_LIBRARY_PATH` for pip-installed NVIDIA cuBLAS/cuDNN
libraries found inside the chosen Python venv) and, optionally, a KWS drop-in.

Dry-run first (prints unit to stdout, writes nothing):

```bash
./server/install-service.sh --speaker-ip <SPEAKER_IP> --bind-ip <SERVER_IP> \
    --kws-backend whisper_win --kws-config /abs/path/to/deploy_config.json
```

Install (`--apply`) and enable:

```bash
./server/install-service.sh --speaker-ip <SPEAKER_IP> --bind-ip <SERVER_IP> \
    --kws-backend whisper_win --kws-config /abs/path/to/deploy_config.json \
    --python /abs/path/to/venv/bin/python --enable-linger --apply

systemctl --user enable --now hermes-speaker-audio.service
systemctl --user status hermes-speaker-audio.service
journalctl --user -u hermes-speaker-audio.service -f
```

Notes:
- `After=... hermes-gateway.service` in the template assumes your Hermes gateway
  runs as a user unit named `hermes-gateway.service`. If your gateway runs under a
  different unit name (or in Docker/system scope), edit the `After=` line in the
  generated unit so `systemd` doesn't log ordering warnings. The bridge itself
  starts fine either way and, by default, **plays an error chime instead of spawning
  a cold CLI process** if the gateway is unreachable (opt in to CLI fallback via
  `HERMES_SPEAKER_ALLOW_CLI_FALLBACK=1` or `HERMES_SPEAKER_USE_GATEWAY=0`).
- `--enable-linger` lets user services run after you log out (`loginctl enable-linger`).
- Example drop-ins live in `server/systemd/dropins/` (Polish `whisper_win`, English
  `pyopen_wakeword`, opt-in remote auto-volume fallback, gateway `runs` transport,
  `whisper_last_word` + BUSY barge-in, experimental `whisper_pure`).

### Optional music & volume HTTP service (`hermes-music.service`)

Add `--with-music-service` to `install-service.sh` to also render/install
`hermes-music.service` (`server/systemd/hermes-music.service.in`, running
`server/music_server.py` on HTTP port `8795` and PCM port `8794`):

```bash
./server/install-service.sh --speaker-ip <SPEAKER_IP> --bind-ip <SERVER_IP> \
    --kws-backend whisper_win --kws-config /abs/path/to/deploy_config.json \
    --with-music-service --apply
systemctl --user enable --now hermes-music.service
```

The rendered music unit shares `HERMES_SPEAKER_STATE_DIR` and `HERMES_SPEAKER_IP`
with the bridge, so bridge HTTP, music HTTP and speaker TCP all use the **same
token** automatically. For music streaming you also need external `ffmpeg`
(radio presets and direct URLs) and, for YouTube, external `yt-dlp` + Node.js —
see the full guide: **[`MUSIC-AND-VOLUME.md`](MUSIC-AND-VOLUME.md)**. Voice
wake/ASR/TTS work without `hermes-music.service` at all (only bridge
`/api/volumes` and `/api/volume` return `503` until it is started).

### Optional health watchdog (recovers from dead KWS after CUDA OOM)

In normal operation `systemd` (`Restart=always`) restarts the bridge only if the
process exits. If the GPU runs out of memory while a KWS worker is encoding, an old
bug let the process stay "active" with a dead wake-word detector. This bridge now:
1. Counts consecutive KWS worker errors and stops the KWS worker after
   `max_consecutive_errors` (5) consecutive failures, setting `healthy=False`.
2. Also catches and counts exceptions thrown inside synchronous KWS `feed()` in
   the PCM receiver thread (`kws_healthy` becomes `False` after 20 consecutive errors).
3. Makes `/healthz` return **HTTP 503 (`degraded: ...`)** while KWS is unhealthy.

To auto-restart the user service on `/healthz` failure, use the included cooldown-aware
script `server/health-watchdog.sh` from cron (e.g. every minute):

```cron
* * * * * /abs/path/to/server/health-watchdog.sh >> /tmp/hermes-watchdog.log 2>&1
```

It does nothing when healthy and restarts at most once per
`HERMES_SPEAKER_WATCHDOG_COOLDOWN` seconds (default `180`).

---

## 4. CUDA / GPU notes (measured on GTX 1050 Ti 4 GB, Pascal CC 6.1)

Facts measured during development on a GTX 1050 Ti (Pascal, no tensor cores) with
CTranslate2 4.9.x:

- Use `compute_type=int8` (`int8_float32` internally — `int8` weights, FP32
  accumulation; CTranslate2 reports `Allow INT8: true`).
- **`float16` does NOT work on Pascal (`CC 6.1`)** — CTranslate2 raises
  `ValueError: Requested float16 compute type...` (`Allow FP16: false` — requires
  tensor cores). Do not switch to `float16` on GTX 10-series cards.
- **`float32` on GPU does not fit** on a 4 GB card next to the bridge (~3.2 GB of
  weights alone → OOM).
- **Do NOT trim `pad_or_trim` / skip the 30 s (3000-frame) mel padding** to "speed
  up" short windows. Tested both by overriding `feature_extractor.pad_or_trim` and
  by slicing inside `WhisperModel.encode`: both caused hallucination loops and
  degraded FLEURS `pl_pl` WER from **5.15% to 21.9% / 40.4%** (and slowed 4 s windows
  to 6–11 s). Keep full 30 s mel framing — `faster-whisper` handles that internally.
- **PyAV 19 compatibility (why the bridge decodes WAVs itself):** fresh `pip install faster-whisper`
  (1.2.1) today pulls `av` 19.x (declared `av>=11` without an upper bound). PyAV 19 removed
  the `metadata_errors` argument from `av.open()`, which breaks `faster-whisper`'s
  `decode_audio(path)` / `transcribe("file.wav")` with `TypeError: open() got an unexpected
  keyword argument 'metadata_errors'`. This bridge never passes file path strings to
  `transcribe()`: it decodes WAVs with Python's stdlib `wave` + numpy
  (`decode_wav_float32_mono` — selecting one channel for multi-channel WAVs, never
  averaging PDM channels, and linearly resampling non-16 kHz uploads to 16 kHz) and passes
  `np.float32` samples directly to `WHISPER.transcribe(samples, ...)`, bypassing PyAV
  decoding altogether. Compressed non-WAV files uploaded to `/v1/audio/query` are not
  supported (send 16-bit or 32-bit PCM WAV).
- Measured `large-v3-turbo` int8 on GTX 1050 Ti (single model instance):
  - 4 s sliding window with `bridge` preset (`beam_size=1`): **~1.7–2.2 s**;
    `word_timestamps=True` adds only **~0.04 s**.
  - Final command transcription of 31 s with VAD (`improved_prompt`): **~3.2–3.6 s**
    (`beam_size=1` vs `5` differs by only ~0.3 s — encoder dominates). 48 s: **~4.7–5.3 s**.
  - `BatchedInferencePipeline` gave negligible improvement on single long
    utterances with VAD (~4.46 s vs ~4.75 s).
- Whisper `small` int8 on the same GPU transcribed a 4 s window in **~0.70–0.98 s**
  (avg ~0.81 s — ~2.5× faster than turbo), but FLEURS `pl_pl` WER rose from **5.15%
  to 14.23%** with word-level errors, so windows stay on `large-v3-turbo` in the
  reference configuration. You can still set `HERMES_SPEAKER_LIVE_MODEL=small` for
  weak GPUs — it trades transcription accuracy for speed.
- CPU-only boxes: `HERMES_SPEAKER_LIVE_DEVICE=cpu` works for `small` (int8) for
  testing, but `large-v3-turbo` on an older 4-core i5 (AVX2, int8) took **107 s for
  4 s of audio** — impractical. For CPU-only setups pair `small`/`medium` ASR with
  the CPU `pyopen_wakeword` KWS backend (no GPU KWS VRAM needed).
- CUDA library path: when running `faster-whisper` int8 from pip wheels, cuBLAS and
  cuDNN `.so` files come from `nvidia-cublas` / `nvidia-cudnn` wheels (e.g. installed
  into your venv's `site-packages/nvidia/cublas/lib` and `nvidia/cudnn/lib`).
  `install-service.sh` adds them to `LD_LIBRARY_PATH` automatically. In a manual
  shell set `LD_LIBRARY_PATH=<venv>/lib/python3.13/site-packages/nvidia/cublas/lib:<venv>/lib/python3.13/site-packages/nvidia/cudnn/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}`.

### Do not load extra Whisper models on a full 4 GB GPU while the bridge runs

During production bring-up on a 4 GB GTX 1050 Ti, loading a second Whisper model
onto `cuda` while the bridge (~1.7 GB) and WhisperWinKws were resident caused
`CUDA failed with error out of memory` inside `WhisperWinKws`, followed by
`cudaErrorInvalidDevice`. In the old code the KWS thread hung **silently**: the
service stayed `active`, `/healthz` returned `ok` and mic level logs continued,
while wake-word detection was dead. Our KWS worker now surfaces this through
`healthy=False` and `/healthz` 503 — pair it with the watchdog above, and run model
benchmarks only while the bridge service is temporarily stopped. Restart the
service after a real CUDA OOM rather than expecting in-process CUDA context recovery.

---

## 5. Hermes Agent gateway (`/v1/runs` or `/chat`), barge-in and single command queue

- **Gateway mode (`HERMES_SPEAKER_USE_GATEWAY=1`, default):** bridge talks to
  `HERMES_SPEAKER_GATEWAY_URL` (default `http://127.0.0.1:8642`). Authentication:
  `Authorization: Bearer <key>` where `<key>` comes from
  `HERMES_SPEAKER_GATEWAY_KEY`, else `API_SERVER_KEY` env, else `API_SERVER_KEY=...`
  in `HERMES_SPEAKER_GATEWAY_ENV_FILE` (default `$HERMES_HOME/.env`, i.e.
  `~/.hermes/.env`).
- **Dedicated durable API session (`GW_SESSION_TITLE`):** bridge finds or creates
  a session titled `HERMES_SPEAKER_GATEWAY_SESSION` (default `hermes-speaker-api`)
  via `GET /api/sessions?limit=200` and `POST /api/sessions`
  (`{"title": ..., "source": "api_server"}`), preferring `source == "api_server"` and
  never a `local` session. The session ID is cached in `<state_dir>/session-state.json`
  and rotated after `HERMES_SPEAKER_SESSION_MAX_AGE_SECONDS` (default `86400` = 24 h).
  It is **never deleted or recreated on cancellation or barge-in** — on admission
  `404` the bridge first verifies with `GET /api/sessions/{sid}` that the session is
  genuinely gone before creating a new one.
- **Default transport `runs` (`HERMES_SPEAKER_GATEWAY_TRANSPORT=runs`):**
  - `POST /v1/runs` with `{"input": prompt, "session_id": sid, "if_busy": "interrupt"}`
    (`if_busy: "interrupt"` lets the gateway's FIFO authority interrupt an in-flight
    turn instead of rejecting with `409 session_active_turn`). Expected response:
    HTTP `202` JSON `{"run_id": ...}` (if gateway returns `405`, bridge falls back to
    `/chat` transport automatically for that call).
  - Bridge polls `GET /v1/runs/{run_id}` every `HERMES_SPEAKER_RUN_POLL_SECONDS`
    (default `0.4` s) until a terminal status (`completed` with non-empty `output`,
    `failed`, `cancelled`, `interrupted`) or `HERMES_SPEAKER_LLM_TIMEOUT` (default
    `120` s). Transient poll timeouts / early 404s retry until deadline.
  - **Cancellation / barge-in:** when local `cancel_event` or voice epoch changes,
    the bridge calls `POST /v1/runs/{run_id}/stop` asynchronously (in a background
    thread so the worker releases within ~0.4 s) and raises `CommandCancelled` —
    stale TTS is **never** synthesized or played for an interrupted turn.
- **`chat` transport (`HERMES_SPEAKER_GATEWAY_TRANSPORT=chat` or 405 fallback):**
  `POST /api/sessions/{id}/chat` with `{"message": prompt}`; follows compression
  continuation `session_id` responses on the same conversation without resetting
  the rotation clock; on HTTP `404` confirms via `GET /api/sessions/{sid}`; on HTTP
  `409` retries up to 2 times with interruptible `2.0` s sleeps (runs transport
  retries 409 with `1.5` s sleeps).
- **No CLI fallback on gateway failure by default:** when the gateway fails,
  times out or is unreachable, `ask_hermes` raises `RuntimeError` and the bridge
  plays the error chime (`ERROR` event) cleanly instead of spawning `hermes chat -c`
  (which could hit 409 against a busy session or run on a different session).
  CLI runs **only** when `HERMES_SPEAKER_USE_GATEWAY=0` (CLI-only mode) or
  `HERMES_SPEAKER_ALLOW_CLI_FALLBACK=1` (explicit opt-in). The CLI command is
  `<hermes binary> chat -c <HERMES_SPEAKER_SESSION> --create-if-missing -q <prompt> --oneshot -Q`
  (`180` s timeout, binary located via `HERMES_SPEAKER_HERMES_BIN`, `PATH` or
  `$HERMES_HOME/hermes-agent/.hermes/bin/hermes`).
- **One bounded command queue (`HERMES_SPEAKER_QUEUE_MAXSIZE`, default `1`):**
  `main()` runs a single queue consumer (`command_queue_worker`) so at most one
  LLM/TTS turn executes at a time. Submitted voice items pass `command_allowed`
  (word-count gate, `MAX_COMMAND_WORDS`, noise phrases and repetition filter) and a
  `DEDUP_SECONDS` (default `60` s) exact-command deduplication window (voice items
  only; cleared on barge-in so you can repeat a command immediately). If the queue
  is full, oldest waiting voice intent is superseded cleanly (no dangling HTTP
  waiters and balanced `task_done()` accounting). Accepted commands are re-transcribed
  from full `command_audio` with final ASR (`transcribe_command_audio`, passing a
  `float32` numpy array — PyAV-safe) and stripped with `clean_command_text` (only
  leading/trailing standalone wake word, never interior text).
- **BUSY barge-in (`HERMES_SPEAKER_BARGE_IN_BUSY=1`, default on):** while Hermes is
  thinking (`BUSY`, blue LED) KWS keeps listening. After `BARGE_IN_MIN_BUSY_SECONDS`
  (default `0.8` s) a wake hit calls `on_voice_barge_in()` (increments `VOICE_EPOCH`,
  sets `cancel_event` on current execution, cancels queued voice items with
  `event.set()`, stops in-flight gateway `run_id` via `/stop`) and plays `CHIME1`
  into a fresh red `ARMED` command stage — without HTTP 409 and without touching
  your durable session. `PLAYING` (green LED / speaking) barge-in is **off by
  default** (`HERMES_SPEAKER_BARGE_IN_PLAYING=0`) because L05G has no AEC on the mic
  path (opt-in barge-in during `PLAYING` requires wake age ≥ 1.5 s). A `BUSY`
  watchdog (`HERMES_SPEAKER_MAX_BUSY_SECONDS`, default `240` s) recovers the bridge
  back to `SESSION`/`IDLE` if a turn never completes.

### Endpoint modes (`HERMES_SPEAKER_ENDPOINT_MODE`)

Default is `whisper_last_word` (`HERMES_SPEAKER_ENDPOINT_SILENCE_MS=1000`,
`HERMES_SPEAKER_ENDPOINT_VAD_GUARD=1`), replacing the old fixed 4 s acoustic close:

- **`whisper_last_word` (default):** Whisper sliding windows supply word timestamps
  anchored to the **capture clock** (snapshot time minus remaining window duration,
  so GPU inference time never inflates silence age). A command cuts once
  `now - last_word_end >= silence_s` AND there are at least `silence_s` of verified
  audio tail after the last word inside **continuous transcribed Whisper coverage**
  (`covered_until - last_word_end >= need_tail`; coverage intervals from accepted
  windows are merged only across gaps ≤ `HERMES_SPEAKER_COVERAGE_MAX_GAP_MS`, so
  untranscribed blind gaps between slow GPU windows are never mistaken for silence).
  With `VAD_GUARD=1`, `SpeechTailTracker` (20 ms WebRTC VAD if `webrtcvad` is
  installed, otherwise RMS-based loud-frame fallback — never blocks on `webrtcvad`)
  checks that the trailing `silence_s` of real mic audio contains no active speech
  above adaptive noise-floor threshold (`max(min_rms, 1.6 * p10)`), plus word-level
  RMS check (`ENDPOINT_WORD_MIN_RMS`). Window length adapts to measured/cadence
  inference time (`seconds >= elapsed + silence_s` bounded by `max_command_seconds`)
  so windows overlap.
- **`whisper_pure` (experimental, opt-in via `95-whisper-pure-experimental.conf.example`
  with `ENDPOINT_SILENCE_MS=4000`):** uses **only Whisper outputs** for cut decisions
  (`vad_guard` forced off, per-word RMS gate off, `word_min_prob` filter) and forces
  fast window preset `bridge` (`temperature=0.0`, `beam_size=1`, `initial_prompt` hint)
  with a single English warning if `WAKE_ASR_PRESET` points to `improved*`. Uses the
  same continuous coverage tracking (`covered_until`) so blind gaps never trigger
  false cuts.
- **`acoustic`:** legacy channel-RMS silence timer (`END_OF_SPEECH_SECONDS`, default
  `4` s after `last_speech_at` with `asr_catching_up` guard).
- **Lossless handoff in all modes:** `accept_pending_command` passes the **full**
  `command_audio` up to the moment of acceptance to the final full-utterance Whisper
  (`improved_prompt` with `vad_filter=True` by default in the `whisper_win` drop-in
  or your configured `HERMES_SPEAKER_ASR_PRESET`) — it never destructively slices off
  unverified audio recorded after the last Whisper window. Optional
  `trim_to_last_word=True` trims only when the entire trailing range is inside
  continuous verified silence coverage.

### Single-word commands and noise filter

`command_allowed` and the wake engine share `command_word_count_allowed`:
- Minimum words: `HERMES_SPEAKER_MIN_COMMAND_WORDS` (default `2`).
- Exact whole-utterance single-word allowlist: `HERMES_SPEAKER_SINGLE_WORD_COMMANDS`
  (language-aware default: Polish `stop,pauza,wstrzymaj,wznów,dalej`, English
  `stop,pause,mute,unmute,next,resume`; matching folds diacritics/NFKD and matches
  the **entire** normalized utterance, never a substring). Deliberately excludes
  one-word `włącz`/`wyłącz`/`turn` so room/TV hallucinations cannot switch lights on/off.
- `HERMES_SPEAKER_MAX_COMMAND_WORDS` (default `30`), known hallucination phrases and
  `Counter >= 3` word-repetition rejection filter out common Whisper noise loops.

---

## 6. Environment variable reference

### Network and paths

| Variable | Default | Description |
|---|---|---|
| `HERMES_SPEAKER_IP` | *(empty)* | Speaker LAN IP. Used for source-IP checks on PCM/events ports and as target for notifications to port `8767`. Set this. |
| `HERMES_SPEAKER_BIND` | `0.0.0.0` | Address server sockets (`8765`, `8766`, `8768`) bind to. Bind to your LAN interface IP to reduce exposure. |
| `HERMES_SPEAKER_HTTP_PORT` | `8765` | HTTP server port. |
| `HERMES_SPEAKER_PCM_PORT` | `8766` | Microphone PCM ingest port. |
| `HERMES_SPEAKER_NOTIFY_PORT` | `8767` | Speaker TCP control port (target port on speaker). |
| `HERMES_SPEAKER_EVENT_PORT` | `8768` | Speaker playback-done event port. |
| `HERMES_SPEAKER_BRIDGE_URL` | `http://127.0.0.1:8765` (in `say.py`) | Base URL used by `say.py` (also referenced in agent instructions when non-default). |
| `HERMES_SPEAKER_STATE_DIR` | `$XDG_DATA_HOME/hermes-l05g` or `~/.local/share/hermes-l05g` | Token, `last-command.wav`, `last-transcript.txt`, `last-response.txt`, `results/`. |
| `HERMES_SPEAKER_TOKEN_FILE` | `<state_dir>/token` | Token file path (shared by `say.py` and `speaker_volume.py`). |
| `HERMES_SPEAKER_TOKEN` | *(unset)* | Direct token string override (avoids reading token file). |
| `HERMES_HOME` | `~/.hermes` | Hermes Agent home directory (used for `.env` and CLI cwd defaults). |
| `HERMES_SPEAKER_HERMES_BIN` | auto (`PATH` then `$HERMES_HOME/hermes-agent/.hermes/bin/hermes`) | Path to Hermes CLI binary. |
| `HERMES_SPEAKER_GATEWAY_ENV_FILE` | `$HERMES_HOME/.env` | File read for `API_SERVER_KEY` if env key vars are unset. |
| `HERMES_MUSIC_HTTP_BASE` | `http://127.0.0.1:8795` | Base URL of optional music service (`music_server.py`) for bridge proxy endpoints `GET /api/volumes` and `POST /api/volume` (Bearer protected; 503 JSON `music service unavailable` if music service unreachable). |

### Language, ASR, TTS and LLM

| Variable | Default | Description |
|---|---|---|
| `HERMES_SPEAKER_WAKE_LANGUAGE` | `pl` | Primary language switch: `pl` → wake words `hermes`/`hermesie`/`hermez`; `en` → `hermes` with optional `hey` prefix (`hey hermes`). Falls back to `HERMES_SPEAKER_LANGUAGE`. |
| `HERMES_SPEAKER_ASR_LANGUAGE` | `= WAKE_LANGUAGE` | Explicit Whisper ASR language code (overrides wake language if you want cross-language setups). |
| `HERMES_SPEAKER_TTS_BACKEND` | `wilga` (recommended default) | `wilga`, `command` (external TTS CLI, no shell) or `http` (OpenAI-compatible `/v1/audio/speech` server). When `command`/`http` is selected, `wilga` is not imported at all and can be omitted from pip install. Full TTS recipes and alternatives: **[`TTS.md`](TTS.md)**. |
| `HERMES_SPEAKER_TTS_LANG` | `= WAKE_LANGUAGE` | Language passed to `wilga.load(lang, ...)` when `TTS_BACKEND=wilga`. Wilga supports `"pl"` and `"en"`. |
| `HERMES_SPEAKER_VOICE` | `marta` (pl) / `emma` (en) for `wilga`; `af_heart` default for `http` | Voice ID/name passed to active TTS backend (`wilga` voice ID or `http` `voice` field; ignored by `command` unless your command script reads it itself). Wilga voices: `dorota`, `marta`, `zosia`, `nela`, `tomasz`, `kuba`, `jerzy`; English: `emma`, `henry`, `james`. Wilga TTS (package and models) is CC BY-NC 4.0 (non-commercial) — see `THIRD_PARTY.md` and `TTS.md`. |
| `HERMES_SPEAKER_TTS_THREADS` | `2` | CPU threads for `wilga` synthesis. |
| `HERMES_SPEAKER_TTS_COMMAND` | *(required for `command`)* | External TTS command template (parsed with `shlex.split`, `shell=False`). Placeholders `{out_wav}` (required output WAV path), `{text_file}`, `{text}`; if `{text}`/`{text_file}` absent, text goes to stdin. |
| `HERMES_SPEAKER_TTS_COMMAND_TIMEOUT` / `HERMES_SPEAKER_TTS_TIMEOUT` | `60` | `command` timeout in seconds (`HERMES_SPEAKER_TTS_TIMEOUT` also used by `http` unless command-specific override set). |
| `HERMES_SPEAKER_TTS_URL` | *(required for `http`)* | OpenAI-compatible TTS endpoint URL (e.g. `http://127.0.0.1:8880/v1/audio/speech`). |
| `HERMES_SPEAKER_TTS_MODEL` | *(unset)* | Optional `model` field in `http` TTS JSON payload. |
| `HERMES_SPEAKER_TTS_API_KEY` | *(unset)* | Optional `Authorization: Bearer` key for `http` TTS server. |
| `HERMES_SPEAKER_TTS_SPEED` | *(unset)* | Optional float `speed` field in `http` TTS JSON payload. |
| `HERMES_SPEAKER_LIVE_MODEL` | `large-v3-turbo` | `faster-whisper` model name or local directory. |
| `HERMES_SPEAKER_LIVE_DEVICE` | `cuda` | `cuda` or `cpu`. |
| `HERMES_SPEAKER_LIVE_COMPUTE` | `int8` | CTranslate2 compute type (`int8` recommended; see §4 for Pascal `float16` limitation). |
| `HERMES_SPEAKER_ASR_PRESET` | `bridge` | Final command transcription preset: `bridge` (`beam_size=1`, no VAD) or `improved` / `improved_prompt` / `beam1_vad` (`beam_size=5` except `beam1_vad`=1, `vad_filter=True`, `no_speech_threshold=0.6`, `hallucination_silence_threshold=1.5`, `condition_on_previous_text=False`). `improved_prompt` also passes `initial_prompt`. |
| `HERMES_SPEAKER_WAKE_ASR_PRESET` | `bridge` | Preset used for fast sliding windows inside the wake state machine (`bridge` recommended there even when final preset is `improved_prompt`). |
| `HERMES_SPEAKER_ASR_PROMPT` | clean built-in prompt for language (PL or EN smart-home words, no personal names) | Custom `initial_prompt` for `improved_prompt` and `improved` ASR — set your own room/entity vocabulary here if you want domain priming. |
| `HERMES_SPEAKER_WAKE_PROMPT_HINT` | `Hermes` | `initial_prompt` hint passed to fast `bridge` windows. |
| `HERMES_SPEAKER_WAKE_WORDS` | *(auto by language)* | Comma-separated custom wake-word list overriding the built-in language set. |
| `HERMES_SPEAKER_USE_GATEWAY` | `1` | `1` = use Hermes gateway; `0` = use CLI directly (`hermes chat`). On gateway failure CLI runs **only** if `HERMES_SPEAKER_ALLOW_CLI_FALLBACK=1` is also set. |
| `HERMES_SPEAKER_GATEWAY_TRANSPORT` | `runs` | Gateway transport: `runs` (`/v1/runs` with `if_busy=interrupt`, poll + `/stop`; falls back to `/chat` on HTTP 405) or `chat` (`/api/sessions/{id}/chat`). |
| `HERMES_SPEAKER_ALLOW_CLI_FALLBACK` | *(unset / `0`)* | Set `1` to explicitly allow spawning cold CLI `hermes chat -c` after gateway failure. Off by default so gateway hiccups never spawn duplicate sessions or CLI 409s. |
| `HERMES_SPEAKER_GATEWAY_URL` | `http://127.0.0.1:8642` | Hermes gateway API base URL. |
| `HERMES_SPEAKER_GATEWAY_KEY` | *(unset)* | Gateway bearer API key (overrides `API_SERVER_KEY` env and `.env`). |
| `API_SERVER_KEY` | *(unset)* | Standard Hermes gateway API key env (also read from `.env`). |
| `HERMES_SPEAKER_GATEWAY_SESSION` | `hermes-speaker-api` | Dedicated gateway session title (`source="api_server"`, never `local`). |
| `HERMES_SPEAKER_SESSION_MAX_AGE_SECONDS` | `86400` | Max age (24 h) before the cached durable session ID is rotated (`session-state.json` in state dir). Never rotated on barge-in/cancel. |
| `HERMES_SPEAKER_SESSION` | `hermes-speaker` | CLI `-c` session name used by opt-in CLI mode (`hermes chat -c`). |
| `HERMES_SPEAKER_LLM_TIMEOUT` | `120` | Gateway turn deadline in seconds (`/v1/runs` overall deadline; `/chat` HTTP timeout) and base for HTTP query queue timeout (`LLM_TIMEOUT + 60`). |
| `HERMES_SPEAKER_RUN_POLL_SECONDS` | `0.4` | Poll interval in seconds for `GET /v1/runs/{id}` status checks. |
| `HERMES_SPEAKER_AGENT_PROMPT_FILE` | *(unset)* | Path to custom prompt template file; `{transcript}`, `{say_script}` and `{bridge_url}` placeholders are substituted via literal string replace. |

### Wake / session timing and mic

| Variable | Default | Description |
|---|---|---|
| `HERMES_SPEAKER_SESSION_SECONDS` | `600` | White voice session length (10 min). Refreshed on activity and playback events. |
| `HERMES_SPEAKER_ENDPOINT_MODE` | `whisper_last_word` | Command endpoint mode: `whisper_last_word` (Whisper word end + continuous verified coverage + optional VAD tail guard), `whisper_pure` (Whisper-only cut signals, forces greedy `bridge` windows), `acoustic` (legacy channel-RMS silence). |
| `HERMES_SPEAKER_ENDPOINT_SILENCE_MS` | `1000` | Silence after last Whisper word in ms (clamped `300..5000`). Recommended `4000` with `whisper_pure`. |
| `HERMES_SPEAKER_ENDPOINT_VAD_GUARD` | `1` | `whisper_last_word` tail guard: check trailing audio for active speech via `SpeechTailTracker` (WebRTC VAD if `webrtcvad` installed, else adaptive RMS fallback). Forced `0` in `whisper_pure`. |
| `HERMES_SPEAKER_ENDPOINT_VAD_MIN_RMS` | `180` | Minimum RMS floor for tail speech detection in `SpeechTailTracker`. |
| `HERMES_SPEAKER_ENDPOINT_VAD_HANGOVER_MS` | `120` | Hangover in ms added after last active VAD/RMS frame before quiet clock starts. |
| `HERMES_SPEAKER_ENDPOINT_WORD_MIN_RMS` | `350` | Minimum local word RMS to accept word timestamps in `whisper_last_word` (forced `0` in `whisper_pure`). |
| `HERMES_SPEAKER_ENDPOINT_WORD_MIN_PROB` | `0.45` | Minimum Whisper `word.probability` kept in `whisper_pure` words list. |
| `HERMES_SPEAKER_ENDPOINT_MIN_TAIL_MS` | *(auto)* | Explicit minimum verified tail in ms (default auto: `silence_s` without VAD guard, `0` with VAD guard where tail_speech check applies). |
| `HERMES_SPEAKER_ENDPOINT_TAIL_MARGIN_MS` | `300` | Margin after last word in ms used **only** if opt-in `trim_to_last_word=True` trimming is called (bridge passes full untrimmed `command_audio` by default). |
| `HERMES_SPEAKER_COVERAGE_MAX_GAP_MS` | `50` | Maximum gap in ms when merging adjacent Whisper window coverage intervals (`covered_until` never jumps larger blind gaps). |
| `HERMES_SPEAKER_INTERIOR_WAKE_ENDPOINT` | `1` | Allow Whisper text + word timestamp interior wake-word endpoint cut during `ARMED` (e.g. `"what time is it, Hermes"`). |
| `HERMES_SPEAKER_BARGE_IN_BUSY` | `1` | Listen for wake word during `BUSY` (blue LED / LLM thinking) to interrupt turn and open new `ARMED` command. |
| `HERMES_SPEAKER_BARGE_IN_PLAYING` | `0` | Opt-in barge-in during `PLAYING` (green LED TTS playback). Off by default — no AEC on L05G mic path. |
| `HERMES_SPEAKER_BARGE_IN_MIN_BUSY_SECONDS` | `0.8` | Minimum time in `BUSY` before a barge-in candidate is accepted (protects against CHIME2 tail false hits). |
| `HERMES_SPEAKER_MAX_BUSY_SECONDS` | `240` | Watchdog: maximum time in `BUSY` before bridge recovers to `SESSION`/`IDLE` cleanly. |
| `HERMES_SPEAKER_QUEUE_MAXSIZE` | `1` | Size of single command queue (`COMMAND_QUEUE`). |
| `HERMES_SPEAKER_DEDUP_SECONDS` | `60` | Window in seconds dropping repeated identical voice command strings (cleared on barge-in). |
| `HERMES_SPEAKER_MIN_COMMAND_WORDS` | `2` | Minimum word count in `command_allowed` unless utterance is an exact match in single-word allowlist. |
| `HERMES_SPEAKER_SINGLE_WORD_COMMANDS` | PL: `stop,pauza,wstrzymaj,wznów,dalej`; EN: `stop,pause,mute,unmute,next,resume` | Comma-separated exact single-word voice commands allowed despite `MIN_COMMAND_WORDS` (playback/control words only). |
| `HERMES_SPEAKER_MAX_COMMAND_WORDS` | `30` | Maximum command word count accepted at intake. |
| `HERMES_SPEAKER_END_OF_SPEECH_SECONDS` | `4` | Acoustic silence duration used by `acoustic` endpoint mode (ignored by `whisper_last_word`/`whisper_pure` cut logic). |
| `HERMES_SPEAKER_MAX_COMMAND_SECONDS` | `60` | Hard cap on ARMED command audio buffer and max ARMED duration (`hard_end`). |
| `HERMES_SPEAKER_SPEECH_RMS` | `250` | Int16 RMS threshold (≈ −42.3 dBFS) for acoustic speech activity tracking. |
| `HERMES_MIC_CHANNEL` | `0` | Channel index (`0` or `1`) extracted from the 2-channel S32_LE stream (channels are not phase-aligned — never averaged). Production validated `0`. |
| `HERMES_MIC_PROCESSING` | unset (`0`) | `1` enables WebRTC NS/AGC/HPF preprocessing (`pywebrtc-audio`). Off by default because it attenuated speech in some clear recordings. |
| `HERMES_MIC_NS_LEVEL` | `1` | WebRTC noise suppression level (0–3, used only if processing enabled). |
| `HERMES_MIC_AGC_MAX_GAIN` | `24` | WebRTC AGC max gain in dB (used only if processing enabled). |
| `HERMES_SPEAKER_AUDIO_DEBUG` | `0` | `1` writes diagnostic WAV windows (`realtime-last-window.wav`, `last-armed-timeout.wav`) to state dir and verbose KWS debug timings for Raven. Off by default. |

### KWS backends

| Variable | Applies to | Default | Description |
|---|---|---|---|
| `HERMES_SPEAKER_KWS_BACKEND` | all | unset (`none`) | `whisper_win`, `pyopen_wakeword` (aliases `pyopen-wakeword`, `tflite`), `raven`, or `none`/`off` (ASR-only wake). |
| `HERMES_SPEAKER_KWS_CONFIG` | `whisper_win` | unset | Path to `deploy_config.json` (`onnx`, `threshold`, `offs`, `whisper_model_path`, optional `encode_bs`). Relative `onnx` in config resolves against config file directory. |
| `HERMES_SPEAKER_KWS_ONNX` | `whisper_win` | config `onnx` | Overrides ONNX path. |
| `HERMES_SPEAKER_KWS_THRESHOLD` | `whisper_win` / `pyopen_wakeword` | config `threshold` (required for `whisper_win`); `0.6` for `pyopen_wakeword` | Logit threshold (`whisper_win`) or probability threshold 0–1 (`pyopen_wakeword`). |
| `HERMES_SPEAKER_KWS_WHISPER` | `whisper_win` | config `whisper_model_path` or `mobiuslabsgmbh/faster-whisper-large-v3-turbo` | Whisper encoder model for KWS (separate `WhisperModel` instance from ASR). |
| `HERMES_SPEAKER_KWS_OFFS` | `whisper_win` | config `offs` or `-4,-3,-2,-1,0,1,2` | Temporal offsets (must match trained head!). |
| `HERMES_SPEAKER_KWS_ENCODE_BS` | `whisper_win` | config `encode_bs` or `8` | Batch size for aligned group encoding. **Keep at 8** — changing it breaks threshold parity. |
| `HERMES_SPEAKER_KWS_COOLDOWN_FRAMES` | `whisper_win` | config `cooldown_frames` or `9` | Trigger cooldown in rows (0.24 s each). **Keep at 9** (2.16 s) — published false-alarm metrics assume cooldown 9; changing it logs a warning. |
| `HERMES_SPEAKER_KWS_DEVICE` | `whisper_win` | `cuda` | Device for KWS Whisper encoder. |
| `HERMES_SPEAKER_KWS_COMPUTE` | `whisper_win` | `int8` | Compute type for KWS Whisper encoder. |
| `HERMES_SPEAKER_TFLITE_MODEL` | `pyopen_wakeword` | bundled `models/hey_hermes.tflite` | Path to a `.tflite` openWakeWord-compatible model (`hey_hermes` or unset uses bundled file). |
| `HERMES_SPEAKER_KWS_CONFIRM_FRAMES` | `pyopen_wakeword` | `3` | Consecutive over-threshold windows required to fire. |
| `HERMES_SPEAKER_KWS_LABEL` | `pyopen_wakeword` | `hey_hermes` | Event label string emitted on wake (logged by bridge). |
| `HERMES_SPEAKER_RAVEN_GATE` | legacy | unset (`0`) | Legacy toggle: `1` selects `raven` backend when `HERMES_SPEAKER_KWS_BACKEND` is unset. |
| `HERMES_SPEAKER_WAKE_TEMPLATES` | `raven` | `<state_dir>/wake-templates` | Directory of user-recorded `.wav` templates. |
| `HERMES_SPEAKER_RAVEN_THRESHOLD` | `raven` | `0.5` | Raven probability threshold. |

### Auto-volume and `speaker_volume.py` CLI

- Production default: auto-volume runs **locally on the speaker** in C++
  (`auto-volume-local` inside `stream-mic.sh`), writing `VOLUME CANDIDATE` over the
  local Unix socket. Server-side remote auto-volume is off by default.
- `HERMES_AUTO_VOLUME_REMOTE` (`0` default): set `1` to enable the server-side
  Python estimator (then `HERMES_AUTO_VOLUME_MIN` `40`, `MAX` `80`, `FLOOR_DB` `-52`,
  `CEIL_DB` `-25`, `INTERVAL` `2.5`, `SETTLE_SECONDS` `4.0` configure it; targets
  pushed to speaker as `VOLUME <n>` on port `8767`).

`python3 server/speaker_volume.py {0..100|auto|up|down|status}` options/vars:
- `--speaker` / `HERMES_SPEAKER_IP` — speaker IP (required).
- `--port` / `HERMES_SPEAKER_NOTIFY_PORT` (`8767`) — control TCP port for set/up/down/auto.
- `--token-file` / `HERMES_SPEAKER_TOKEN_FILE` — token file (defaults to bridge token path).
- `status` uses SSH because TCP `STATUS` on port `8767` means *play status audio*, not query state:
  `--ssh-target` / `HERMES_SSH_TARGET` (default `root@<speaker>`),
  `--ssh-port` / `HERMES_SSH_PORT` (`2222`), `--ssh-key` / `HERMES_SSH_KEY`,
  `--daemon-path` / `HERMES_SPEAKER_DAEMON_PATH` (`/data/hermes/hermes-control-armhf`).

### Health watchdog (`server/health-watchdog.sh`)

`HERMES_SPEAKER_HEALTH_URL` (`http://127.0.0.1:8765/healthz`),
`HERMES_SPEAKER_SERVICE` (`hermes-speaker-audio.service`),
`HERMES_SPEAKER_WATCHDOG_COOLDOWN` (`180` seconds), and `HERMES_SPEAKER_STATE_DIR`
(stamp file location).

---

## 7. Gateway server authentication (important detail)

`Handler` checks `Authorization: Bearer <TOKEN>` on `/v1/audio/result/...`,
`/v1/audio/say`, `/v1/audio/query`, `/api/volumes` and `/api/volume`. `/healthz`
requires no token and returns only `"ok\n"` or `"degraded: <reason>\n"` (no paths,
tokens or transcripts).

`/v1/audio/query` (HTTP text-query-like endpoint returning `audio/wav` synthesized
by the bridge for an uploaded audio clip — it transcribes uploaded audio, runs LLM
and TTS and returns WAV) submits through the same single command queue as voice
commands: besides `401`/`413`/`204` it returns JSON `503` on queue busy/cancelled,
`504` on queue timeout (`HERMES_SPEAKER_LLM_TIMEOUT + 60` s) and `502` on other
pipeline failures.

`GET /api/volumes` and `POST /api/volume` are Bearer-protected proxies to
`HERMES_MUSIC_HTTP_BASE` (default `http://127.0.0.1:8795`); `POST /api/volume`
rejects bodies > 4096 bytes (`413`) and malformed/non-object JSON (`400`) before
forwarding. See [`MUSIC-AND-VOLUME.md`](MUSIC-AND-VOLUME.md) for full schemas.

Result WAV fetch caveat: the speaker URL is `/v1/audio/result/<32 hex id>` (no `.wav`
extension). Because the server deletes a result file after the **first successful
HTTP GET**, if the speaker downloads the file successfully and then `aplay` fails,
its retry fetch gets HTTP 404 and after 3 attempts it reports `ERROR` to port 8768
(returning the bridge to white session or idle cleanly).

On the speaker side, `/data/hermes/token` must contain the same string, and
`control-command.sh` / `stream-mic.sh` send it on connect. File permissions on
speaker: `chmod 600 /data/hermes/token` (and `chmod 700 /data/hermes` is
recommended). Never commit a token file — `.gitignore` excludes `token` and `.env`.

## 8. Virtualized host with GPU passthrough (notes from a KVM/Proxmox VM setup)

The bridge ran well inside a Linux VM (CPU `host` type, Q35 machine, OVMF UEFI)
with a GTX 1050 Ti passed through via VFIO (`vfio-pci` bound to both PCI functions
of the card, `pcie=1`). One non-obvious host quirk we hit on an older Intel Haswell
platform running newer Linux kernels: IOMMU DMAR faults (`DMAR fault by Intel ...
SATA controller`) when passing through with IOMMU superpages enabled — resolved on
the **host** kernel command line with `intel_iommu=on,sp_off iommu=pt` (see public
Linux bug tracker report Launchpad #2174793). If you see PCIe/DMAR faults or the
guest GPU disappearing under load, check host IOMMU logs before blaming the bridge.

---

## 9. Running tests

Server unit tests run offline without GPU, models, TTS or external network:

```bash
python3 -m venv .test-venv && .test-venv/bin/pip install numpy pytest onnxruntime pyserial
# Point HERMES_TEST_WIN_ONNX at the repo's bundled model so parity runs (0 skips):
HERMES_TEST_WIN_ONNX="$PWD/hf/hermes-wake-pl/hermes_win_linear_dyn.onnx" \
    PYTHONDONTWRITEBYTECODE=1 .test-venv/bin/python -B -m pytest -q -p no:cacheprovider server/tests
```

With `numpy`, `pytest` and `onnxruntime` installed and `HERMES_TEST_WIN_ONNX` set to
`hf/hermes-wake-pl/hermes_win_linear_dyn.onnx`, all **169 server tests pass with
0 skips** (bridge, TTS backends, KWS backends incl. real ONNX parity, endpoint
modes and continuous coverage, BUSY barge-in and queue/fencing, clean imports,
music HTTP API, deferred music state machine and installer). Without
`HERMES_TEST_WIN_ONNX` (or without `onnxruntime`), only the real-ONNX parity test is
skipped; `SpeechTailTracker` also runs fine without `webrtcvad` using its RMS
fallback (install optional `webrtcvad-wheels` for WebRTC VAD gating).

(Also remove any `.test-venv` afterwards or put it outside the repo — `.gitignore`
already ignores `.venv` and `venv`.)
