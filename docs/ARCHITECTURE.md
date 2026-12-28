# Architecture

This document describes the end-to-end design of `hermes-l05g`: turning an inexpensive, second-hand Xiaomi L05G smart speaker into a local voice frontend for the [Hermes Agent](https://github.com/NousResearch/hermes-agent) LLM assistant, without cloud-assistant lock-in and without Home Assistant in the audio path.

- **Using and configuring the server:** see [SERVER.md](SERVER.md).
- **Speaker daemons, scripts, and ALSA setup:** see [SPEAKER.md](SPEAKER.md) and [`speaker/README.md`](../speaker/README.md).
- **LEDs, buttons, mute, display, and clock IPC:** see [DISPLAY-AND-BUTTONS.md](DISPLAY-AND-BUTTONS.md).
- **Wake-word backends, thresholds, and model files:** see [WAKE-WORDS.md](WAKE-WORDS.md), [KWS-RESEARCH.md](KWS-RESEARCH.md), and [`kws/README.md`](../kws/README.md).
- **Rooting and UART recovery:** see [UNLOCKING.md](UNLOCKING.md) and [`unlock/README.md`](../unlock/README.md).
- **Threat model and hardening:** see [SECURITY.md](SECURITY.md).
- **Project overview and quick start:** see [`README.md`](../README.md).

---

## 1. Design goals and system split

### Goals

1. **Local voice loop with an agent brain, not a dumb command box.** Wake-word detection, automatic speech recognition (ASR), and text-to-speech (TTS) all run locally on hardware you control. The language model is Hermes Agent itself, reached through its HTTP gateway API (primary) or its CLI (fallback), so voice turns use the same `SOUL` persona, memory, skills, tools, and configuration as the rest of your Hermes installation.
2. **Own conversation context per speaker.** The bridge uses dedicated session titles (`hermes-speaker-api` for gateway API turns and `hermes-speaker` for CLI fallback turns, both configurable via environment variables), separate from interactive CLI chats and from other rooms' speakers. Multiple L05G units can share one Hermes Agent backend while keeping independent conversation threads.
3. **No cloud-assistant dependency and no Home Assistant audio dependency.** Stock Xiaomi/Google/Mi Home pairing is not required for Hermes operation, and Google Cast does not carry microphone audio to a local server. Home Assistant can still be used *by the agent* through tools or APIs, but the audio path never traverses it.
4. **The speaker stays a thin, replaceable audio peripheral.** The L05G has only 512 MiB of RAM, a 32-bit ARMHF userland, no Python, and no compiler. It captures PCM, plays WAV files and chimes, drives LEDs and the 4-digit display, handles physical buttons, and runs a tiny local auto-volume estimator. Everything heavy runs on a separate server/PC.

### Why heavy ML runs on a server with a GPU

| Workload | Where it runs | Why |
|---|---|---|
| Microphone capture, PCM forwarding | Speaker (`arecord`, shell, static C++ pass-through filter) | Hardware access is local; S32_LE stereo capture must be tapped and streamed without modification. |
| Playback of chimes and reply WAVs | Speaker (`aplay` to `hw:0,2`) | Direct ALSA access to the speaker amplifier; playback completion is verified locally. |
| LEDs, display, buttons, mute, TAS5805 volume register | Speaker (one static C++17 control daemon plus thin shell wrappers) | Millisecond response to physical buttons; avoids I²C and `input_event` races from multiple shell pollers. |
| Local automatic volume estimation | Speaker (`auto-volume-local-armhf` in the capture pipe) | Volume control never makes a network round trip and never blocks or rewrites the audio stream. |
| Wake-word detection (KWS) | Server GPU: `large-v3-turbo` encoder (`faster-whisper` / CTranslate2 `int8`) plus tiny linear ONNX probe on CPU | Best-performing Polish wake-word features came from Whisper encoder hidden states, which require far more compute and memory than the L05G has. |
| Command ASR | Server GPU: `faster-whisper` `large-v3-turbo` `int8` on CUDA | `large-v3-turbo` gives substantially lower Polish WER than `small` and tolerates far-field room speech. |
| LLM reasoning, memory, skills, tools | Hermes Agent (gateway HTTP API on the server/loopback, or Hermes CLI subprocess) | Reuses full agent runtime, sessions, and tool ecosystem rather than re-implementing an LLM harness. |
| TTS synthesis | Server CPU by default: Wilga (recommended, `HERMES_SPEAKER_TTS_BACKEND=wilga`); switchable to external `command` or `http` backend | Default Wilga runs on CPU with 2 threads (no extra GPU VRAM pressure). External `command`/`http` TTS does not import `wilga` (see `TTS.md`). |

### Audio path choice and cost angle

A used Xiaomi L05G (sold under labels such as "Mi Smart Speaker Lite" / "Xiaomi Smart Speaker IR Control") is an inexpensive second-hand smart speaker with a decent enclosure and amplifier, a far-field PDM microphone interface, a 4-digit clock display, and physical buttons. It is cheap enough to dedicate to a hackable satellite role rather than keeping it tied to a proprietary cloud assistant.

Once rooted (without flashing boot/system partitions), it streams raw microphone PCM continuously over Wi-Fi to the bridge server at **16 kHz, 2 channels, 32-bit little-endian samples**:

- Raw rate: `16000 samples/s × 2 channels × 4 bytes = 128,000 bytes/s` = **128 kB/s (125 KiB/s, 1.024 Mbit/s)** before TCP overhead.
- Playback returns 48 kHz stereo 16-bit PCM WAVs on demand, which `hw:0,2` consumes natively (`192,000 bytes/s` of audio payload during playback, fetched over HTTP).

That bandwidth is trivial on Wi-Fi and buys full Whisper `large-v3-turbo` quality that could never run on 4× Cortex-A53 with 512 MiB RAM (see [KWS-RESEARCH.md](KWS-RESEARCH.md) for measured CPU ASR timings).

---

## 2. Hardware brief (Xiaomi L05G, PCB AS05G)

Facts below are cross-checked against the project operational notes, hardware bring-up logs, and speaker scripts.

| Item | Documented hardware detail |
|---|---|
| Product labels | Sticker: "Xiaomi Smart Speaker IR Control", model **L05G**. Cast reports "Mi Smart Speaker Lite 2021". Mainboard silkscreen series `AS05x`; board **AS05G**. |
| Reference firmware in staging notes | `system_build_number 1.52.40`, Cast `1.52.272222`, `stable-channel` build track. |
| SoC / CPU | **Amlogic A113X / AXG**: 4× ARM Cortex-A53 cores with NEON; kernel is `aarch64` (ARM64). |
| Userland ABI | **32-bit ARMHF** userland (`glibc 2.27`); cross-compile static ARMHF binaries (`arm-linux-gnueabihf-g++ -std=c++17 -static`). There is no Python interpreter and no compiler on the speaker. |
| RAM | **512 MiB** total (roughly 243 MiB free observed during early tests; ~90 MiB free space on `/data` measured during KWS research). |
| Flash storage | Two NAND devices noted in bring-up: **2 MiB bootloader NAND** plus **256 MiB system NAND**, with UBIFS `data` (`/data`) and persistent overlay upperdirs under `/cache` (`/cache/.system.overlay` for `/system`, `/cache/.chrome.overlay` for `/chrome`). |
| Networking | Wi-Fi (2.4 GHz connection documented on the reference unit; configured through `/data/wifi/wpa_supplicant.conf` which persists outside the system overlay). Hermes needs IP reachability between speaker and server; Mi Home app pairing is not needed. |
| Microphone interface | ALSA capture device **`hw:0,3`** (PDM interface), format **`S32_LE`**, **16,000 Hz**, **2 channels** interleaved (8 bytes per stereo sample frame). Mixer setup: `Audio In Source=VAD`, `pdm gain=8` (one shared gain control for both channels). |
| Microphone hardware vs channels | Hardware notes identify two onboard PDM MEMS microphone packages (`MIC1` / `MIC2`) soldered on the main PCB (verified on teardown photos of sibling `AS05B`/`AS05C` boards and consistent with two independent PDM channels on `hw:0,3`). Staging notes sometimes call the microphone assembly an "array"; **only 2 interleaved channels are captured and exposed to software**, and this documentation treats `ch0` and `ch1` as the two captured PDM channels. |
| Playback | ALSA device **`hw:0,2`**, **`S16_LE`**, **48 kHz**, **2 channels**; amplifier **TAS5805** on `/dev/i2c-0` at 7-bit address `0x2c`. Physical volume is register `0x4C` (`DIG_VOL_CTL`), **not** ALSA `Master` (see [Section 9](#9-automatic-volume-architecture)). |
| Top RGB LED | Three PWM LED class devices: `/sys/class/leds/{red,green,blue}/brightness`; voice feedback uses brightness `48` (`48/255`) on active channels; mute orange uses `red=48, green=16, blue=0`. |
| Front display | 4-character 7-segment display driven by **IS31FL3236** LED driver (`is31fl3236` at I²C `/dev/i2c-1` address `0x3c`; stock kernel char device `/dev/isl32360`). `/dev/hx32030` / `hx3203` is the **ambient light sensor**, not the display. Full protocol: [DISPLAY-AND-BUTTONS.md](DISPLAY-AND-BUTTONS.md). |
| Physical buttons | `/dev/input/event0`, `EV_KEY` code **116** (`0x74`): latching physical mic-mute switch. `/dev/input/event2`: codes **139** (`0x8b`, main action button), **115** (`0x73`, volume `+`), **114** (`0x72`, volume `-`). |
| Power | Original 12 V, 1 A power supply. |
| Serial console (recovery/unlock) | 3.3 V USB-UART, 115200 8N1, no flow control: adapter TX → **TP63** (speaker RX), adapter RX → **TP65** (speaker TX), GND → GND, **never connect VCC**. See [UNLOCKING.md](UNLOCKING.md). |

### Microphone channel rules, `HERMES_MIC_CHANNEL`, and PDM quirks

The two captured PDM channels are **not phase-aligned** with each other. Several rules follow directly from code and field measurements:

1. **Never average `ch0` and `ch1`.** Averaging non-phase-aligned PDM streams causes comb-filter cancellation and degraded recognition. Both the server and local auto-volume select one channel and convert it to mono independently.
2. **Channel default and per-unit verification:**
   - In the shipped public server (`server/speaker_audio_server.py`), `HERMES_MIC_CHANNEL` defaults to **`"0"`** and is validated once per connection: any value other than `0` or `1` logs `Invalid HERMES_MIC_CHANNEL=<value>; falling back to 0` and uses channel `0`. (Historical pre-release code had a literal `"1"` default while the reference production unit set `0` — another reason to set `HERMES_MIC_CHANNEL` explicitly.)
   - The reference production unit and the public systemd unit template both set **`HERMES_MIC_CHANNEL=0`**. All calibrated KWS/ASR captures and legacy templates on the reference unit used raw channel **0**; local `auto-volume-local` also defaults to channel `HERMES_MIC_CHANNEL` (`0` via speaker `hermes-env.sh`).
   - Multi-position microphone comparisons on the reference unit found channel 0 recognized better than channel 1 despite similar or lower RMS. Another unit or PDM wiring state may differ, so verify which channel carries clean speech on your hardware using the 10 s mic-level log below.
3. **Use the built-in 10-second level log to verify channels.** Every 10 seconds the server prints (exact format from `handle_wake_connection`):
   ```text
   Mic levels 10s: ch0 p50=<dB> p90=<dB>dB gate=<pct>% | ch1 p50=<dB> p90=<dB>dB | state=<STATE>
   ```
   - Levels are computed from **0.2-second blocks of 3,200 stereo frames** at 16 kHz (`nf = len(level_pending) // 3200`, timestamps spaced by `0.2` s — this confirms 16 kHz capture, not 48 kHz). Each 32-bit sample is divided by `65536.0` to reach int16-equivalent scale before computing RMS dBFS (`20*log10(max(rms, 1)/32768)`).
   - `gate` is the percentage of those 0.2 s blocks with **channel-0 RMS `< 5.0`** (the gate flag in code tests `ch0` only, even though both channels' dB levels are printed).
   - If `gate >= 99%` (or if remote auto-volume also flags flatline), the server logs `WARNING: Mic flatline suspected ... - PDM data line not delivering acoustic signal`, throttled to once per 300 s while flatline persists, and logs `Mic acoustic signal recovered` when it clears.
4. **Historical PDM data-line stall and recovery.** On the reference unit, PDM data input `din0` (`GPIOA_15`) once latched high across `arecord` disconnect/reconnect cycles: PCM then contained only a decaying DC step-response burst from the PDM high-pass filter followed by near-zero digital silence (`ch0 == ch1`), and `DCLK` (~3.072 MHz, `24.576 MHz / 8`) was still clocking. It survived a 30 s power unplug and soft reboots, but **both microphones returned to normal after a full device factory reset**, indicating a latched PDM/power-domain state rather than a permanently severed trace. Practical takeaway: if you see flatline warnings and identical or decaying channels, try a full reset before declaring the microphone hardware dead. Never raise `pdm gain` based on RMS alone during such a fault — `pdm gain` is shared across both channels anyway.
5. **Optional WebRTC processing is off in production.** `server/mic_processing.py` wraps `pywebrtc_audio.AudioProcessor` with high-pass filter, noise suppression (`ns_level`, env `HERMES_MIC_NS_LEVEL`, default 1), and AGC (`agc_max_gain_db`, env `HERMES_MIC_AGC_MAX_GAIN`, default 24 dB), buffering input to exact 10 ms frames (160 samples at 16 kHz). Testing found it **attenuated speech on some clear recordings**, so production sets `HERMES_MIC_PROCESSING=0` (the server default when unset is also off) and feeds KWS and ASR raw selected-channel PCM.

### Why the stock assistant and Cast are replaced, not repurposed

- **No local microphone API in Google Cast.** Cast on this firmware exposes audio playback (Cast receiver) to the network, not local microphone access; after stock "OK Google", audio goes to Google's assistant path. Impersonating Google's cloud endpoint fails because the device verifies server TLS certificates and hotword detection happens on-device before cloud streaming anyway.
- **The stock hotword engine is closed and bound to Google Assistant.** Firmware inspection found a dedicated hotword stack (`/chrome/cast_shell`, `libassistant.so`, `libassistant_integ.so`, `/chrome/bin/iot_audio_capture`, SODA/Hotmatch events such as `HotwordEvent` / `OnHotwordTrigger` / `HEARD_HOTWORD`, WebRTC VAD/AGC, optional `speaker_models_encrypted.pb.raw` speaker models, and a packaged model resource `resource_hotword.pak` with MD5 metadata, exposed internally over gRPC `AudioInputService/StreamAudioInput` and local sockets). It is a closed downloadable resource, offers no API to teach a custom word such as "Hermes" from a few samples, and its events belong to `cast_shell`.
- **Mi Home / cloud pairing is unnecessary.** After unbinding/reset, removal of `/data/l05g/config_done` (and token files) disables Mi Home cloud pairing without breaking Hermes: Hermes uses only its own `stream-mic.sh` capture stream and port 8767 control channel.
- **Stock processes compete for the single ALSA capture device.**
  - `/bin/mute_service` holds `pcmC0D3c` and announces "the mic is muted" / "the mic's back on" based on digital zero transitions. It is an Android `init` service of non-`oneshot` class: running `kill -9` on it makes `init` immediately respawn it and reclaim the device (`Device or resource busy`). Stopping it cleanly needs service control (`setprop ctl.stop mute_service` or `stop mute_service`), and stock `process_manager` also restarts Cast components.
  - **Early-boot race solved without flashing:** `/init.rc` comes from the `boot` partition ramdisk (`mtd3`) unpacked into RAM on every boot. Editing `/init.rc` on disk therefore does not survive reboot, and project rules forbid flashing `boot`. Instead, a persistent wrapper at `/chrome/client_auth_indiv` on the `/cache/.chrome.overlay` overlay (executed by `/init.rc` line 248, two lines *before* `start mute_service` at line 250) performs four RAM `bind` mounts before stock binaries can start:
    - `/bin/mute_service` and `/bin/input_service` → `hermes-noop_idle` (tiny static ELF that only calls `pause()` in an infinite loop: 0% CPU, opens no devices, never exits so `init` keeps the service state `running` with no restart loop and never plays stock prompts or creates `mic_state`).
    - `/chrome/bin/iot_audio_capture` and `/chrome/cast_cli` → `hermes-noop_exit0` (`return 0` immediately; both belong to `oneshot` services so `init` leaves them `stopped` and never starts `process_manager`, `cast_shell`, `update_engine`, or `crash_uploader`).
  - The wrapper then `exec`s the preserved stock binary `client_auth_indiv.stock` so normal early-init work still runs. Why this matters: without pre-start masking, `mute_service` owned the mic for the first 20–30 seconds of boot, and `process_manager` repeatedly launched OTA `update_engine` package verification loops that starved CPU/IO until `/bin/watchdog` timed out and rebooted the unit roughly every minute. With pre-start stubs, stock audio processes never touch ALSA. Reverting is 100% overlay-only (restore `client_auth_indiv.stock`, unmount bind mounts, reboot); stock squashfs partitions and U-Boot environment are never modified (`saveenv` is never run).
  - `panel_service` and stock `time_show` remain available for the clock display IPC path; the C++ control daemon reads `/dev/input/event0` and `/dev/input/event2` directly (without an exclusive grab). Details: [SPEAKER.md](SPEAKER.md), [DISPLAY-AND-BUTTONS.md](DISPLAY-AND-BUTTONS.md), and [UNLOCKING.md](UNLOCKING.md).

---

## 3. System overview and component diagram

Two network endpoints matter on the speaker:

- An **outbound persistent TCP connection to `<SERVER_IP>:8766`** carrying the mic stream (written by `stream-mic.sh` via `nc` to `HERMES_SERVER_IP` on `HERMES_BRIDGE_PCM_PORT`, defaults `<SERVER_IP>` from speaker config and `8766`).
- A **local TCP listener on port 8767** (`control-loop.sh` → BusyBox `nc -l -p "$HERMES_CONTROL_PORT" -e "$BASE/control-command.sh"`, default port `8767`) that executes control commands from the bridge.

A common misconception from module names is that the C++ binary `hermes-control-armhf` owns TCP 8767 and port 8768. It does **not**: the C++ daemon (`speaker/src/hermes-control-daemon.cpp`) listens **only** on Unix domain socket `HERMES_CONTROL_SOCKET` (default `/tmp/hermes-control.sock`, mode `0600`) and input devices `HERMES_INPUT_EVENT_MUTE` / `HERMES_INPUT_EVENT_KEYS` (defaults `/dev/input/event0` and `/dev/input/event2`). TCP 8767 and 8768 wire messages are handled by `control-loop.sh` and `control-command.sh`, which call the C++ binary over that Unix socket for button/display/volume/mute actions. Speaker network/ALSA/token defaults are loaded from `/data/hermes/hermes-speaker.conf` via `speaker/hermes-env.sh`.

```mermaid
flowchart LR
  subgraph SPK["Speaker: Xiaomi L05G (ARMHF, static binaries and shell)"]
    MIC["PDM mic hw:0,3<br>16 kHz S32_LE stereo"] --> CAP["arecord -D hw:0,3 -f S32_LE -r 16000 -c 2 -t raw"]
    CAP --> AV["auto-volume-local-armhf<br>taps HERMES_MIC_CHANNEL default 0, passes PCM unchanged"]
    TOK["Token file plus newline"] --> NC["BusyBox nc to server 8766"]
    AV --> NC
    BTN["Physical inputs<br>event0 code 116, event2 codes 139/115/114"] --> CDAEMON["hermes-control-armhf --daemon<br>Unix socket hermes-control.sock"]
    AV -.->|VOLUME CANDIDATE n via nonblocking AF_UNIX| CDAEMON
    CDAEMON --> TAS["TAS5805 DIG_VOL_CTL 0x4C<br>I2C-0 addr 0x2c"]
    CDAEMON --> DSP["IS31FL3236 4-digit display<br>I2C-1 addr 0x3c + stock clock IPC"]
    CTRL["control-loop.sh on TCP 8767<br>nc -e control-command.sh"] --> CMD["control-command.sh<br>token check and dispatch"]
    CMD --> LED["led.sh PWM red/green/blue<br>orange override if mic-muted"]
    CMD --> CDAEMON
    CMD --> PLAY["Playback worker subshell<br>curl GET WAV, aplay -D hw:0,2"]
    CHIME["Chime WAVs via aplay -D hw:0,2"] --> SPKOUT["Speaker output 48 kHz S16 stereo"]
    PLAY --> SPKOUT
    PLAY --> ACK["nc to server 8768<br>PLAY / STATUS / ERROR line"]
  end

  subgraph SRV["Bridge server / PC (Python, GPU)"]
    WAKESRV["TCP 8766 listener<br>HERMES_SPEAKER_IP check when set, token line<br>WAKE_GENERATION guard"] --> PCMCONV["S32LE stereo to mono S16<br>HERMES_MIC_CHANNEL, optional WebRTC<br>10 s mic level and flatline logs"]
    PCMCONV --> RWE["RealtimeWhisperWake<br>state machine, 0.05 s control loop<br>separate ASR thread"]
    RWE -->|PCM feed| KWS["KWS backend: WhisperWinKwsWake,<br>PyOpenWakeKws CPU TFLite, or RavenWake"]
    KWS -->|wake hits returned| RWE
    ASR["Shared faster-whisper large-v3-turbo int8<br>sliding windows and final command"] --> RWE
    RWE -->|start_command submit to single COMMAND_QUEUE| CMDRUN["command_queue_worker<br>single turn consumer, epoch fenced"]
    ASR --- CMDRUN
    CMDRUN --> HASK["ask_hermes with HERMES_LOCK and cancel_event"]
    CMDRUN --> SYN["synthesize with TTS_LOCK<br>active TTS backend to 48 kHz stereo S16 WAV"]
    HASK --> PUB["publish_result uuid WAV<br>RESULTS dir, umask 077"]
    SYN --> PUB
    NOTIFY["notify_speaker with retries<br>TCP 8767"] --> CTRL
    RWE --> NOTIFY
    CMDRUN --> NOTIFY
    DONE["playback_done_server TCP 8768<br>peer check when IP set, token check"] --> RWE
    HTTP["ThreadingHTTPServer HTTP 8765<br>/healthz, /v1/audio/result, /say, /query,<br>/api/volumes, /api/volume"] --> PUB
    HTTP --> SYN
    HTTP --> CMDRUN
  end

  subgraph HERM["Hermes Agent runtime"]
    GW["Hermes gateway HTTP API<br>POST /v1/runs + poll + /stop<br>or POST /api/sessions/id/chat"] 
    CLI["Optional Hermes CLI<br>opt-in only hermes chat -c --oneshot"]
    SAYS["Agent tool call: say.py text<br>HTTP POST /v1/audio/say"]
  end

  NC ==>|TCP 8766 token line then raw S32_LE stereo PCM| WAKESRV
  NOTIFY ==>|TCP 8767 TOKEN command newline| CTRL
  PLAY -.->|HTTP 8765 GET result id with Bearer, one-shot fetch| HTTP
  ACK ==>|TCP 8768 TOKEN PLAY or STATUS or ERROR| DONE
  HASK ==>|HTTP POST /v1/runs or chat with Bearer API_SERVER_KEY| GW
  HASK -->|opt-in only ALLOW_CLI_FALLBACK or USE_GATEWAY 0| CLI
  SAYS --> HTTP
  SAYS -.->|invoked by Hermes during tool work| HASK
```

*Diagram note:* edges labelled `HTTP 8765 GET ...` show the speaker-initiated pull of result WAVs (speaker → server request, server → speaker response). Synthesis on `/v1/audio/say` runs in the HTTP handler thread on the server, not in `command_queue_worker` (`say.py` bypasses `HERMES_LOCK` so progress messages still play during a running LLM turn).

---

## 4. End-to-end audio capture, conversion, and synthesis

### 4.1 Speaker capture pipeline (`speaker/stream-mic.sh`)

`stream-mic.sh` sources `$BASE/hermes-env.sh` (default `BASE=/data/hermes`, overridable via `HERMES_BASE_DIR`), which loads optional `$BASE/hermes-speaker.conf` (`HERMES_CONF`) and exports shared defaults. Core loop (`stream-mic.sh`):

```sh
while true; do
  (
    cat "$HERMES_TOKEN_FILE"
    echo
    if [ -x "$BASE/auto-volume-local-armhf" ]; then
      arecord -q -D "$HERMES_ALSA_CAPTURE_DEVICE" -f "$HERMES_MIC_FORMAT" -r "$HERMES_MIC_RATE" -c "$HERMES_MIC_CHANNELS" -t raw \
        | "$BASE/auto-volume-local-armhf"
    else
      arecord -q -D "$HERMES_ALSA_CAPTURE_DEVICE" -f "$HERMES_MIC_FORMAT" -r "$HERMES_MIC_RATE" -c "$HERMES_MIC_CHANNELS" -t raw
    fi
  ) | "${HERMES_BUSYBOX:-/sbin/busybox}" nc "$HERMES_SERVER_IP" "$HERMES_BRIDGE_PCM_PORT"
  sleep 1
done
```

Before the loop, `stream-mic.sh` exits with status `1` and prints an error naming `hermes-speaker.conf` if `HERMES_SERVER_IP` is empty, or if token file `HERMES_TOKEN_FILE` is not readable. Defaults from `speaker/hermes-env.sh`: `HERMES_TOKEN_FILE=/data/hermes/token` (`$BASE/token`), `HERMES_BRIDGE_PCM_PORT=8766`, `HERMES_ALSA_CAPTURE_DEVICE=hw:0,3`, `HERMES_MIC_FORMAT=S32_LE`, `HERMES_MIC_RATE=16000`, `HERMES_MIC_CHANNELS=2`. `HERMES_SERVER_IP` has no hardcoded default — set it in `/data/hermes/hermes-speaker.conf` on the speaker.

Key properties:

- **First line on the wire:** the contents of `$HERMES_TOKEN_FILE` followed by a newline (`cat "$HERMES_TOKEN_FILE"` then `echo`), written straight into `nc` **before** any PCM bytes.
- **Exact capture format by default:** `arecord -q -D hw:0,3 -f S32_LE -r 16000 -c 2 -t raw` — raw headerless **16 kHz, 2-channel, 32-bit signed little-endian (`S32_LE`)** samples. Each stereo frame is `2 × 4 = 8` bytes; byte stream is `128,000 bytes/s` at default rate. There is no 48 kHz step anywhere on the microphone path (`48 kHz` is only playback `hw:0,2` and TTS/chime WAVs).
- **Transparent auto-volume tap:** when `auto-volume-local-armhf` exists, it sits between `arecord` and `nc`, writes every input byte to stdout unchanged and immediately (no delay line on stdout), and analyzes frames in a separate `StereoChannelAccumulator` from channel `HERMES_MIC_CHANNEL` (default `0`) on the side. If `arecord` stops (EOF on stdin), `auto-volume-local` exits and `nc` closes, so `stream-mic.sh` reconnects cleanly after a 1 s pause. If the binary is missing, `arecord` pipes straight to `nc`.
- **Stream lifecycle:** `start-wake.sh` runs `night-guard.sh ensure-daemons` (supervises C++ control daemon), runs `prepare-audio.sh` **before** any night-gate exit so stock audio services never own PCM, sets display `CLOCK`, checks `night-guard.sh allowed` (default `HERMES_NIGHT_MODE=off` → always true; optional `schedule` mode in Section 9.4), starts `control-loop.sh`, and starts `stream-mic.sh` unless `/data/hermes/mic-muted` exists (if muted, LED orange). `prepare-audio.sh` first issues `setprop ctl.stop` (or `stop`) for `mute_service`, `input_service`, `iot_audio`, `cast_receiver` so Android `init` stops them cleanly instead of respawning after `SIGKILL`, ensures stock `time_show` is running for clock IPC, applies bind-mount stubs (`stock-services.sh apply`), and sets `SPK unmute on`, volume restore (`volume-guard.sh restore` → daemon TAS5805 register, **not** fake `Master`), `Audio In Source=VAD`, and `pdm gain=${HERMES_MIC_GAIN}` (default `8`). `stop-wake.sh` stops `control-loop.sh`, `stream-mic.sh`, and `nc -l` processes and cleans PID files; it **does not** stop the C++ button/display/mute daemon. Physical mute uses the daemon's own stream stop/start helpers (Section 9).

### 4.2 Server PCM receive, framing, and S32 → S16 conversion

`wake_server()` (`server/speaker_audio_server.py`) listens on TCP `PCM_PORT` (`HERMES_SPEAKER_PCM_PORT`, default `8766`) bound to `SERVER_IP` (`HERMES_SPEAKER_BIND`, default `"0.0.0.0"`) with `SO_REUSEADDR`, backlog `2`. On `accept()` it closes any peer with `address[0] != SPEAKER_IP` **when `SPEAKER_IP` (`HERMES_SPEAKER_IP`) is non-empty**; if `HERMES_SPEAKER_IP` is unset, peer-IP filtering is disabled on accept (token check still applies, but notifications are skipped — always set `HERMES_SPEAKER_IP`). Accepted sockets get a daemon handler thread (`handle_wake_connection`).

Inside `handle_wake_connection(conn, address)`:

1. Reads the first line with `conn.makefile("rb").readline()`, strips whitespace, and compares to `TOKEN`; mismatch returns (closes socket) immediately. Requires `WAKE_ENGINE` non-null.

Inside `handle_wake_connection(conn, address)`:

1. Reads the first line with bounded `conn.makefile("rb").readline(1024)` (at most 1,024 bytes — prevents unbounded line buffering), strips whitespace, decodes UTF-8 with replacement on errors, and compares to `TOKEN` (bridge token from `read_or_create_token` — Section 5.7); mismatch returns (closes socket) immediately. Requires `WAKE_ENGINE` non-null.
2. Builds optional `WebRTCMicProcessor` if `HERMES_MIC_PROCESSING == "1"`, and resolves `channel = int(os.environ.get("HERMES_MIC_CHANNEL", "0"))` once per connection (validated to `0` or `1`, otherwise warning and `0`).
3. Under `WAKE_CONN_LOCK`, increments global `WAKE_GENERATION`, stores `my_generation`, calls `engine.clear()`, and calls `auto_volume.reset_window()`. This makes the newest connection authoritative and resets audio/KWS context (see [Section 10](#10-reliability-design-lessons-and-known-sharp-edges)).
4. Loop: `reader.read1(65536)` returns currently available bytes without waiting to fill 64 KiB. If `b""` (EOF), breaks.
   - **Stale-connection check before parsing:** if `my_generation != WAKE_GENERATION`, breaks immediately, so a superseded socket reader stops touching engine state as soon as another chunk arrives.
   - Prepends `pending` leftover bytes from previous read and truncates to `usable = len(data) - (len(data) % 8)` so every processed unit is a whole 8-byte stereo frame.
   - Interprets bytes with `np.frombuffer(data[:usable], dtype="<i4").reshape(-1, 2)` → shape `(N, 2)` `int32`.
   - Updates the 10 s rolling level diagnostic and flatline detector (Section 2).
   - If `HERMES_AUTO_VOLUME_REMOTE == "1"` (default `"0"`): feeds channel 0 to Python `AutoVolumeEstimator.observe(..., background=engine.state in {"IDLE", "SESSION"})` and enqueues any returned target to `auto_volume_worker` (which sends `VOLUME <target>` over 8767).
   - Selects channel `stereo[:, channel]` using `channel` from `HERMES_MIC_CHANNEL` (default `"0"`, validated `0` or `1`):
     ```python
     mono = np.clip(stereo[:, channel] / 65536.0, -32768, 32767).astype("<i2")
     ```
     Dividing by `65536.0` (`2^16`) scales full-scale 32-bit signed integers down to int16 range; clipping guarantees no wrap-around before the `<i2` little-endian cast.
   - Optional `WebRTCMicProcessor.process(mono)` if `HERMES_MIC_PROCESSING == "1"`; otherwise `mono` is untouched.
   - Calls `engine.push(mono)` — non-blocking handoff (microseconds-scale Python work, no Whisper call on this thread). In `WhisperWinKwsWake` (`async_feed=True`), KWS `feed()` only slices PCM into ≤8,192-byte pieces and enqueues them.

Internal mono S16 stream parameters after channel extraction:

- Sample rate **16 kHz**, format **S16_LE**, 1 channel → **32,000 bytes/s** (16,000 samples/s).
- `RealtimeWhisperWake` keeps a `bytearray` ring `self.audio` capped at `audio_cap_bytes = int(max_command_seconds * 32000)` bytes (`HERMES_SPEAKER_MAX_COMMAND_SECONDS`, default `60.0` → 1,920,000 bytes = **60 s** of mono audio).

### 4.3 TTS synthesis (`synthesize()` in `server/speaker_audio_server.py`)

- TTS backend is built once in `init_runtime()` via `build_tts_backend()` from `server/tts_backends.py` and stored in `_TTS_BACKEND` (and mirrored to `TTS`). Models/backends are initialized at runtime startup (`main()`), never at module import. All synthesis goes through `synthesize(text)`, which delegates to `_TTS_BACKEND.synthesize(text)` (and `TTS_LOCK` serializes concurrent calls from voice replies, `/v1/audio/query` and `/v1/audio/say`). Backend selection is `HERMES_SPEAKER_TTS_BACKEND` (`wilga` default/recommended, `command`, `http`) — full reference and alternatives in [`TTS.md`](TTS.md).
- **`wilga` backend (`WilgaTtsBackend`, default):** lazy-imports `wilga` only when selected and calls `wilga.load(TTS_LANG, threads=int(os.environ.get("HERMES_SPEAKER_TTS_THREADS", "2")))` where `TTS_LANG = os.environ.get("HERMES_SPEAKER_TTS_LANG", LANGUAGE)`. Default voice comes from `HERMES_SPEAKER_VOICE` or `default_voice(lang)`: **`"marta"`** for Polish, **`"emma"`** for English. Conversion is bit-exact with production:
  ```python
  samples = np.asarray(self._tts.speak(text, voice=self.voice), dtype=np.float32)  # Wilga native 24 kHz mono
  pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
  resampled = np.repeat(pcm, 2)                      # exact 2x sample repetition: 24 kHz -> 48 kHz
  stereo = np.column_stack((resampled, resampled)).ravel()  # duplicate mono into L and R
  # wave module writes channels=2, sampwidth=2, framerate=48000
  ```
- This default path uses **zero-order-hold upsampling** (each 24 kHz sample repeated twice) plus channel duplication — fast on CPU, deterministic, and produces a standard 48 kHz stereo S16_LE WAV (`44-byte` canonical RIFF header, 192,000 data bytes per second) matching `aplay -D hw:0,2`.
- **`command` backend (`CommandTtsBackend`):** runs `HERMES_SPEAKER_TTS_COMMAND` split with `shlex.split()` and `subprocess.run(..., shell=False)` with placeholders `{out_wav}`, `{text_file}`, `{text}` (or stdin text when `{text}`/`{text_file}` are absent); converts the produced PCM WAV via stdlib `wave` + numpy linear resampling to 48 kHz stereo S16. `wilga` is never imported in this mode.
- **`http` backend (`HttpTtsBackend`):** POSTs OpenAI-compatible JSON (`input`, `voice`, `response_format: "wav"`, optional `model`/`speed`, optional Bearer key) to `HERMES_SPEAKER_TTS_URL` and converts returned WAV bytes to 48 kHz stereo S16. `wilga` is never imported in this mode either.
- Chime WAVs in `assets/` / `/data/hermes/` are likewise **48 kHz stereo S16** files, measured durations:
  - `chime-session.wav`: **0.335 s** (played by `SESSION`, also used by wake-sample recording script)
  - `chime-armed.wav`: **0.335 s** (played by `CHIME1`)
  - `chime-accepted.wav`: **0.47 s** (played by `CHIME2`)
  - `chime-followup.wav`: **0.335 s** (played by `FOLLOWUP`)
  - `chime-timeout.wav`: **0.355 s** (played by `TIMEOUT`, which the speaker handler supports; the current engine sends `IDLE`/`WHITE` on timeouts instead — see Section 8).

### 4.4 Speaker playback device and real volume register

- Playback uses `aplay -q -D hw:0,2 <file.wav>` — direct ALSA hardware device.
- `amixer sset Master ...` controls an **OEM softvol plug with `slave` = `null`** and has **no effect** on physical loudness; `aplay -D hw:0,2` also bypasses it.
- Actual loudness is **TAS5805 `DIG_VOL_CTL` register `0x4C`** written via SMBus byte-data ioctl on `/dev/i2c-0` (chip address `0x2c`, register book 0 page 0 explicitly selected):
  - volume `0` → register `0xFF` (digital mute);
  - volume `1..100` → register `0x94 - value` (`100` → `0x30` = 0 dB; each LSB step is **0.5 dB**).

---

## 5. Network protocols, ports, and wire formats

### 5.1 Port summary

Server port/bind environment variables (`speaker_audio_server.py`): `HERMES_SPEAKER_BIND` (bind address for server TCP/HTTP listeners, default **`0.0.0.0`** = all interfaces), `HERMES_SPEAKER_HTTP_PORT` (`8765`), `HERMES_SPEAKER_PCM_PORT` (`8766`), `HERMES_SPEAKER_NOTIFY_PORT` (`8767` — target port on speaker that `notify_speaker` connects to), `HERMES_SPEAKER_EVENT_PORT` (`8768`), and `HERMES_SPEAKER_IP` (speaker IP used for source-IP checks on `8766`/`8768` and notification target; default empty). Speaker-side port/token variables (`speaker/hermes-env.sh`): `HERMES_BRIDGE_HTTP_PORT` (`8765`), `HERMES_BRIDGE_PCM_PORT` (`8766`), `HERMES_CONTROL_PORT` (`8767`), `HERMES_CALLBACK_PORT` (`8768`), `HERMES_TOKEN_FILE` (`/data/hermes/token`). Defaults below use the default ports.

| Port / socket (defaults) | Where bound / listened | Direction | Protocol & payload | Authentication / filtering |
|---|---|---|---|---|
| TCP **8766** | Server (`wake_server`, binds `(HERMES_SPEAKER_BIND, HERMES_SPEAKER_PCM_PORT)`, default `0.0.0.0:8766`) | Speaker → server (long-lived stream) | First line `<TOKEN>\n` (max 1,024 B read via `readline(1024)`), then continuous raw `<i4` stereo S32_LE at 16 kHz | If `HERMES_SPEAKER_IP` is set, peer IP must equal it on accept (otherwise filter skipped); first line must equal `TOKEN`; `WAKE_GENERATION` single-active-stream guard |
| TCP **8767** | Speaker (`control-loop.sh` running `"$BUSYBOX" nc -l -p "$HERMES_CONTROL_PORT" -e "$BASE/control-command.sh"`, default port `8767`) | Server → speaker (one short TCP connection per command) | Single line `<TOKEN> <COMMAND> [ARG]\n`, payload built by server as `f"{TOKEN} {command}\n".encode("utf-8")` | `control-command.sh` uses `read -r AUTH COMMAND ARG` and exits `1` if `AUTH != TOKEN` or `COMMAND` empty. Speaker itself has no IP allowlist on 8767 |
| TCP **8768** | Server (`playback_done_server`, binds `(HERMES_SPEAKER_BIND, HERMES_SPEAKER_EVENT_PORT)`, backlog 4, default `8768`) | Speaker → server (one short TCP connection per playback outcome) | `<TOKEN> PLAY\n` or `<TOKEN> STATUS\n` on success; `<TOKEN> ERROR\n` on failure | If `HERMES_SPEAKER_IP` is set, peer IP must equal it (`if SPEAKER_IP and address[0] != SPEAKER_IP`); bounded `readline(1024)` split into exactly 2 fields, `line[0] == TOKEN`, `line[1] in {"PLAY","STATUS","ERROR"}` |
| HTTP **8765** | Server (`_ThreadingHTTPServer` subclass of `ThreadingHTTPServer` with `daemon_threads = True`, `allow_reuse_address = True`, binds `HERMES_SPEAKER_BIND` + `HERMES_SPEAKER_HTTP_PORT`) | Bidirectional HTTP request/response (speaker fetches or posts; agent/server tools post) | JSON / raw WAV / binary WAV responses | `Authorization: Bearer <TOKEN>` on all endpoints **except** `/healthz` (`authorized()` requires non-empty `TOKEN` and exact header match) |
| AF_UNIX `HERMES_CONTROL_SOCKET` (default `/tmp/hermes-control.sock`, speaker-local only) | Speaker (`hermes-control-armhf --daemon`) | Local processes on speaker → C++ daemon (one request/reply line, closes after one command) | Plain text line e.g. `STATUS\n`, `VOLUME CANDIDATE 50\n`, `VOICE START\n`, `MUSIC SET 20\n` | Filesystem permissions: socket mode `0600`; 200 ms receive timeout, one command per connection |
| TCP **8770** (`HERMES_MUSIC_CTRL_PORT`) | Speaker (`music-loop.sh` running `busybox nc -l -p ... -e music-control.sh`) | Server music service (`music_server.py`) → speaker music control | `<TOKEN> <COMMAND> [ARG]\n` (`START [vol]`, `VOICE_STOP`, `STOP`, `STATUS`, `DEFER_START`, `MVOL ...`, `VVOL ...`, `VOLSTATUS`) | Token first line (`read AUTH COMMAND ARG`); `STATUS` is read-only. Detailed in [MUSIC-AND-VOLUME.md](MUSIC-AND-VOLUME.md) |
| TCP **8794** (`HERMES_MUSIC_PCM_PORT`) | Server music service (`music_server.py` PCM listener) | Speaker (`music-stream-run.sh` `nc`) → server PCM decoder sink | Raw 48 kHz stereo S16_LE PCM (no framing) from `ffmpeg` | **Source-IP allowlist** = `HERMES_SPEAKER_IP` (loopback-only `127.0.0.1` if unset); one active `client_sock` |
| HTTP **8795** (`HERMES_MUSIC_HTTP_PORT`) | Server music service (`MusicHTTPServer`) | Bridge proxy / `music.py` / speaker `music-voice.sh` → `music_server.py` | JSON REST (`/api/volumes`, `/api/volume`, playback endpoints, `/api/voice/pause`, `/api/voice/resume`) | **Bearer token on every route** (`secrets.compare_digest`), 64 KiB body cap. Bridge `/api/volumes` & `/api/volume` proxy it with Bearer auth |

### 5.2 TCP 8767 control commands and `notify_speaker` retry behavior

Server side (`notify_speaker(command, attempts=8, quiet=False)`):

- If `SPEAKER_IP` (`HERMES_SPEAKER_IP`) or `TOKEN` is empty, logs `Speaker notify skipped: HERMES_SPEAKER_IP or token not configured` (unless `quiet=True`) and returns `False` immediately — **notifications are never sent when `HERMES_SPEAKER_IP` is unset**.
- Otherwise opens a fresh TCP connection with `socket.create_connection((SPEAKER_IP, NOTIFY_PORT), timeout=5)` (`NOTIFY_PORT` = `HERMES_SPEAKER_NOTIFY_PORT`, default `8767`), sends `f"{TOKEN} {command}\n"` via `sendall`, and closes the socket immediately (it does not wait for playback or chime completion, and never reads any reply bytes).
- On `OSError`, sleeps **0.25 s** and retries up to **8 attempts** total. If all fail, logs `Speaker notification failed: <first word>` unless `quiet=True` and returns `False` (never raises).

Speaker side:

- `control-loop.sh` validates `HERMES_CONTROL_PORT` is numeric and loops on `"$BUSYBOX" nc -l -p "$HERMES_CONTROL_PORT" -e "$BASE/control-command.sh" 2>"$ERROR"` where `BUSYBOX` defaults to `/sbin/busybox` (`HERMES_BUSYBOX`), `TMP_DIR` defaults to `/tmp` (`HERMES_TMP_DIR`), and `ERROR="$TMP_DIR/hermes-control-error.log"`.
  - Stderr is **overwritten** (`>`), never appended. This prevents recurrence of an earlier failure where an orphaned `nc` held port 8767 and 1,014,906 `Address already in use` errors filled the 32 MB `/tmp` tmpfs to 100%.
  - Sleeps 1 s **only** when `nc` exit status is non-zero **and** the error file is non-empty. BusyBox `nc` can exit with status 1 after serving a normal client; skipping the sleep for an empty error log keeps normal sequential commands fast.
  - `control-loop.sh` serves **one TCP connection at a time**, and `control-command.sh` runs state/chime handlers synchronously (`aplay` for chimes runs in the foreground of that handler). Back-to-back commands can therefore arrive while `nc` is finishing the previous handler — this is why `notify_speaker`'s 8 × 0.25 s retry loop exists.
- `control-command.sh` runs `read -r AUTH COMMAND ARG` (`-r` prevents backslash escapes): `AUTH` gets the first whitespace-separated field (token), `COMMAND` the second field, and `ARG` receives **the entire remaining text of the line including spaces**. It exits `1` unless `AUTH == TOKEN` and `COMMAND` non-empty. For `TEXT` and `DISPLAY_RAW` it splits `$ARG` safely into arguments with globbing disabled (`set -f; set -- $ARG; set +f; "$CLIENT" DISPLAY TEXT "$@"` — so `*` or `?` characters in display text never expand to filesystem filenames) and forwards to `hermes-control-armhf`.
- Some daemon-backed handlers (`MUTE`, `VOLUME_UP`, `VOLUME_DOWN`, `VOLUME_SET`, `VOLUME_GET`, `MUSIC_VOLUME_SET`, `MUSIC_VOLUME_UP`, `MUSIC_VOLUME_DOWN`) run `"$CLIENT" ...` in the foreground, so the C++ CLI's `OK ...` / `ERR ...` status line goes to script stdout — which `nc -e` connects to the 8767 socket. `notify_speaker` never reads it (closes after `sendall`), so this is harmless; custom 8767 clients should not block waiting for a reply on chime/LED or `PLAY`/`STATUS` commands (which write nothing on 8767). Unknown commands print `Unknown control command` to stderr and exit `2`.
- Music/voice hooks in `control-command.sh` call `music-voice.sh` non-fatally (`sh ... 2>/dev/null || true`): `CHIME1` and `CHIME2` pause music locally and enter daemon `VOICE` state **without** resuming it (music stays paused while recording/thinking); `WHITE`/`IDLE` resume voice unconditionally; `SESSION`/`FOLLOWUP`/`TIMEOUT` pause for the chime and resume with the returned `voice_gen` (`VOICE END <gen>`). Full rules in [MUSIC-AND-VOLUME.md](MUSIC-AND-VOLUME.md).

### 5.3 Playback wire lines and 8768 acknowledgements (exact strings)

All strings below are cross-checked against `speaker/control-command.sh` and `server/speaker_audio_server.py` (`playback_done_server`):

- When the server wants a reply or status WAV played, it sends on 8767:
  - `PLAY <result_id>` (from `command_queue_worker` after `process_voice_command` for a voice item, preceded internally by `EVENTS.put(("START", "PLAY"))` under `TURN_LOCK` after epoch check), or
  - `STATUS <result_id>` (from `/v1/audio/say`, preceded by `EVENTS.put(("START", "STATUS"))`).
  Here `<result_id>` is `uuid.uuid4().hex` — 32 lowercase hex characters — and `$ARG` in `control-command.sh` is that `<result_id>`.
- `control-command.sh` handles `PLAY|STATUS`:
  1. Requires `HERMES_SERVER_IP` non-empty and **validates `$ARG` result id** against shell pattern `''|*[!0-9A-Za-z-]*` — an empty id or any character outside `[0-9A-Za-z-]` is rejected with `Invalid result id` (exit `2`, preventing path traversal / URL injection). Server-generated `uuid4().hex` ids (32 lowercase hex characters) always pass.
  2. Kills a previous `aplay` recorded in `$TMP_DIR/hermes-aplay.pid` **only after verifying** `/proc/<pid>/cmdline` contains `aplay` (PID-reuse guard), and kills a previous playback worker recorded in `$TMP_DIR/hermes-play-worker.pid` **only after verifying** its `cmdline` contains `control-command.sh` and its PID is not the current script's PID (`$$`).
  3. Spawns a **background subshell** with stdin `/dev/null` and stdout/stderr redirected to `"$TMP_DIR/hermes-play.log"` (overwritten per playback worker), and the parent records the spawned subshell PID `$!` in `"$TMP_DIR/hermes-play-worker.pid"` and exits immediately so `control-loop.sh` can accept further 8767 commands (volume, mute) **while speech is playing**.
  4. Inside the background worker: writes a fresh per-worker token `WTOKEN` (from `/proc/sys/kernel/random/uuid`, fallback timestamp+PID) to `$TMP_DIR/hermes-play-worker.token`, uses temp path `OUT="$TMP_DIR/hermes-reply-$$.wav"`, and installs `trap 'cleanup_play' 0`. `cleanup_play` kills `APID` only if it still matches `hermes-aplay.pid` and — **only if `hermes-play-worker.token` still equals this worker's `WTOKEN`** — calls `music-voice.sh resume "$VGEN"` (generation-guarded `VOICE END`, so a superseded worker never unpauses music over a newer chime or voice turn) and removes `OUT` and `hermes-play-worker.pid`. It calls `music-voice.sh pause` (capturing `VGEN`), sets LED `green` and display `PLAY`, and loops up to **3 attempts**:
     - `curl -fsS --max-time 40 -H "Authorization: Bearer $TOKEN" "http://$HERMES_SERVER_IP:$HERMES_BRIDGE_HTTP_PORT/v1/audio/result/$ARG" -o "$OUT" && [ -s "$OUT" ]` (`HERMES_BRIDGE_HTTP_PORT` defaults to `8765`);
     - runs `aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE"` (default `hw:0,2`) in background, records its PID in `hermes-aplay.pid`, and `wait`s for it;
     - breaks on `aplay` exit code `0`; otherwise removes pidfile, sleeps **1 s** and retries (up to 3 total attempts).
  5. Sends the acknowledgement to `$HERMES_SERVER_IP` on `$HERMES_CALLBACK_PORT` (default `8768`) via `echo ... | "$BUSYBOX" nc`:
     - on `played=1`, it executes `echo "$TOKEN $COMMAND"` where `$COMMAND` is literally the word `PLAY` or `STATUS` (not the result id!), producing exact wire lines:
       ```text
       <TOKEN> PLAY
       ```
       or
       ```text
       <TOKEN> STATUS
       ```
     - on failure after 3 attempts, it executes `echo "$TOKEN ERROR"`, producing:
       ```text
       <TOKEN> ERROR
       ```
  6. Sleeps **1 s** handoff grace (in background worker only — never blocks port 8767) and runs explicit `exit 0` (busybox `ash` on L05G does not fire EXIT traps at natural subshell end) so `cleanup_play` always runs (removing `"$OUT"` and doing the generation-guarded `music-voice.sh resume`).

- Server `playback_done_server()` accepts on `EVENT_PORT` (`8768` default), checks `if SPEAKER_IP and address[0] != SPEAKER_IP: continue` (skips non-speaker peers when `HERMES_SPEAKER_IP` is set, with `conn.close()` guaranteed by `finally`), reads one bounded line `conn.makefile("rb").readline(1024)` and splits on whitespace. Mapping to internal `EVENTS` queue tuples:

| Wire line (after token) | Condition in `playback_done_server` | Internal `EVENTS` tuple | Meaning for `RealtimeWhisperWake` |
|---|---|---|---|
| `<TOKEN> PLAY` | `len==2`, `line[0]==TOKEN`, `line[1]=="PLAY"` | `("DONE", "PLAY")` | A `PLAY` playback finished; `source` string used only in log message |
| `<TOKEN> STATUS` | `line[1]=="STATUS"` | `("DONE", "STATUS")` | A `STATUS` playback finished |
| `<TOKEN> ERROR` | `line[1]=="ERROR"` | `("ERROR", "")` | Playback failed after retries, or used by bridge to signal command failure |

- **Why `DONE` is trustworthy:** `DONE` is only sent after a non-empty HTTP download **and** `aplay` exits successfully. A green LED with silence followed by `ERROR` indicates GET/`aplay` trouble — inspect `/tmp/hermes-play.log`, HTTP logs, and whether the result file was already consumed.

### 5.4 HTTP 8765 API (`Handler` in `server/speaker_audio_server.py`)

`Handler` extends `BaseHTTPRequestHandler`, `server_version = "HermesSpeakerAudio/2.0"`. Requests are handled concurrently by `_ThreadingHTTPServer` (`ThreadingHTTPServer` with `daemon_threads = True` and `allow_reuse_address = True`). `authorized()` checks `bool(TOKEN) and self.headers.get("Authorization") == f"Bearer {TOKEN}"`.

| Method & path | Auth | Request constraints | Success response | Side effects / error codes |
|---|---|---|---|---|
| `GET /healthz` | None | Exact path `/healthz` | **`200`** `text/plain` body `b"ok\n"` when KWS healthy; **`503`** `text/plain` body `b"degraded: <reason>\n"` when unhealthy (`kws_unhealthy` or `kws_feed_unhealthy`) | Runs `health_status()` (checks `WAKE_KWS.healthy` and `WAKE_ENGINE.kws_healthy` — details below). Returns no tokens, paths, or transcripts |
| `GET /v1/audio/result/<id>` | Bearer | `<id>` must match `re.fullmatch(r"/v1/audio/result/([0-9a-f]{32})", self.path)` (32 lowercase hex chars; query strings do not match) | `200`, `audio/wav`, exact `Content-Length` | Reads `RESULTS/<id>.wav`, writes bytes, then `path.unlink(missing_ok=True)` — **one-shot delete after serving**. Missing file → `404`; bad/missing token → `401`; any other path → `404` |
| `POST /v1/audio/say` | Bearer | `Content-Length` integer in `1..4096` (else `413`, including `length < 1` or `> 4096`); JSON object with `text`, `text = str(payload.get("text", "")).strip()` non-empty and `len(text) <= 300` (else `400`) | `200`, `application/json`, body `{"ok":true}\n` | Synthesizes TTS under `TTS_LOCK` (does **not** call LLM), publishes `uuid` WAV in `RESULTS`, enqueues `("START", "STATUS")` on `EVENTS`, sends `STATUS <id>` to speaker via 8767. Does **not** wait for speaker playback to finish — returns once TTS is synthesized and playback command dispatched. Malformed JSON/Content-Length → `400`; bad token → `401` |
| `POST /v1/audio/query` | Bearer | `Content-Length` integer in `44 .. 20*1024*1024` bytes (`44 B` to `20 MiB`, non-integer `Content-Length` → `400`, out-of-range → `413`); body is a complete WAV file (`transcribe` decodes via `wave`+numpy to `float32` — PyAV-safe) | `200`, `audio/wav` with the synthesized response WAV bytes directly in the HTTP response; `204` (empty body) if transcription is empty | Writes body to `NamedTemporaryFile` (always unlinked in `finally`), runs `transcribe(path)`. If non-empty: calls `submit_http_command(transcript)` (`http=True` item on shared `COMMAND_QUEUE` — serialized with live voice turns, never touches speaker `EVENTS`/8767). Queue worker runs full pipeline and unlinks its `RESULTS` WAV into HTTP response. Errors: `503` JSON on `CommandBusy`/`CommandCancelled`, `504` JSON on queue timeout (`LLM_TIMEOUT + 60` s), `502` JSON on other failure |
| `GET /api/volumes` | Bearer | None beyond auth | Passes through music HTTP status and JSON body from `GET {HERMES_MUSIC_HTTP_BASE}/api/volumes` (`200` typically) | Proxies to `HERMES_MUSIC_HTTP_BASE` (default `http://127.0.0.1:8795`) with `Authorization: Bearer <bridge TOKEN>` and 4 s timeout. Music service unreachable → `503` JSON `{"ok": false, "error": "music service unavailable"}` |
| `POST /api/volume` | Bearer | `Content-Length` ≤ 4096 (`413` above; bad/missing/non-int → `400`), valid JSON object (`400` otherwise) | Passes through music HTTP status (e.g. `200`, `400`, `503`) and JSON body | Validates JSON shape locally before forwarding to `{HERMES_MUSIC_HTTP_BASE}/api/volume` with Bearer + JSON content-type. Music unreachable → `503` JSON `music service unavailable` |

How KWS health reaches `/healthz` (new in the public hardened bridge — the historical staging bridge had a static `ok` `/healthz`):

- `health_status()` returns `(False, "kws_unhealthy")` if `WAKE_KWS is not None` and `getattr(WAKE_KWS, "healthy", True)` is False; otherwise `(False, "kws_feed_unhealthy")` if `WAKE_ENGINE` has `kws_healthy` False; otherwise `(True, "ok")`.
- `WhisperWinKwsWake` counts `consecutive_errors` in its background worker (reset to `0` on success) and by default stops the worker after `max_consecutive_errors = 5` consecutive raised exceptions, setting `healthy` False. `PyOpenWakeKws` is pure CPU and exposes `healthy = True`.
- `RealtimeWhisperWake.kws_healthy` is False if `_kws_consecutive_errors >= kws_max_consecutive_errors` (`20` consecutive exceptions from synchronous `feed()` calls caught by the `_feed_kws` wrapper in `push`) or if `self.raven.healthy` is False.
- Optional **`server/health-watchdog.sh`** (for cron or a systemd user timer — see [SERVER.md](SERVER.md)) checks `HERMES_SPEAKER_HEALTH_URL` (default `http://127.0.0.1:8765/healthz`) with `curl -fsS --max-time 5` and runs `systemctl --user restart "$HERMES_SPEAKER_SERVICE"` (default `hermes-speaker-audio.service`) on failure, at most once per `HERMES_SPEAKER_WATCHDOG_COOLDOWN` seconds (default `180`, timestamp file in `HERMES_SPEAKER_STATE_DIR`). **Caveat:** a native CUDA call that hangs forever *without* raising a Python exception never increments error counters, so it may not turn `/healthz` into 503 unless HTTP itself stalls; `/healthz` also does not check `BUSY`/`PLAYING` duration (Section 10.4). Never load extra CUDA models on a full 4 GB GPU while the bridge runs.

Notes on result fetching and retries:

- `publish_result()` writes `RESULTS / f"{uuid.uuid4().hex}.wav"` before any speaker notification, so a `PLAY`/`STATUS` notification always refers to an existing file.
- One-shot deletion happens **after** `send_bytes` completes. If `send_bytes` raises mid-write (e.g. client disconnect `BrokenPipeError`), `unlink` is not reached and the file survives for a later retry. If `send_bytes` finished writing to the socket buffer (so the file is already unlinked) but `aplay` fails locally on the speaker, retrying the GET on the speaker will receive `404` for attempts 2–3 and then report `ERROR`. Also, results that are never fetched remain in `RESULTS` until cleaned manually — there is no background garbage collector in the server.

### 5.5 Push playback model vs synchronous `/v1/audio/query` model

There are two deliberately separate ways audio leaves the server:

1. **Push model (normal voice interaction and `say.py`):** bridge synthesizes/publishes a named WAV under `RESULTS/<uuid>.wav`, updates internal state via `EVENTS` (`START` → `PLAYING`), and sends `PLAY <id>` or `STATUS <id>` over TCP 8767. The speaker then **pulls** the WAV over HTTP GET 8765, plays it locally with `aplay`, and reports completion on TCP 8768.
   - Decouples LLM/TTS completion from speaker fetch and playback.
   - Speaker controls `aplay` lifecycle, handles 3 fetch/play attempts, keeps 8767 free for volume/mute commands during speech, and never claims `DONE` before `aplay` actually succeeded.
2. **Synchronous query API (`POST /v1/audio/query`):** caller uploads a WAV file in the POST body and receives the synthesized answer WAV bytes **directly in the HTTP response** (or `204` for empty transcript). The turn runs on the **shared single command queue** (`http=True` item, so it never overlaps a voice LLM/TTS turn on `VOICE_EPOCH`-fenced worker), but does **no** 8767 push, no 8768 ACK and no `EVENTS` state transitions. On the speaker, `ask-hermes.sh <seconds>` uses this path for manual testing: it records a WAV with `arecord`, posts it with `curl`, plays the returned file locally with `aplay`, and removes temporary files.

```mermaid
sequenceDiagram
  participant U as User voice
  participant S as Speaker L05G
  participant B as Bridge server state machine
  participant H as Hermes Agent gateway or CLI
  participant W as TTS backend on server

  Note over S,B: Unmuted stream-mic.sh continuously sends token line then 16 kHz S32LE stereo PCM over TCP 8766
  U->>S: First Hermes in IDLE
  S->>B: PCM stream on TCP 8766
  B->>B: KWS hit in IDLE, flush audio and KWS
  B->>S: TCP 8767 SESSION
  Note over S: White LED, CLOCK display, chime-session.wav

  U->>S: Second Hermes in white SESSION
  S->>B: PCM stream on TCP 8766
  B->>B: KWS hit in SESSION, enter ARMED, flush
  B->>S: TCP 8767 CHIME1
  Note over S: Red LED, ARMED countdown, chime-armed.wav

  U->>S: Speaks command then verified last-word silence or wake endpoint
  S->>B: PCM stream on TCP 8766
  B->>B: Accept into BUSY, fresh PCM snapshot, clear
  B->>S: TCP 8767 CHIME2
  Note over S: Blue LED, BUSY timer, chime-accepted.wav

  par Single command_queue_worker processes voice item
    B->>B: faster-whisper final transcription then clean_command_text and command_allowed
    B->>H: POST /v1/runs if_busy=interrupt with wrapper (or /chat transport)
    opt Long task with tools (optional progress updates)
      H->>B: POST /v1/audio/say with JSON text (say.py)
      B->>W: synthesize status text under TTS_LOCK
      W-->>B: 48 kHz stereo WAV
      B->>B: Publish status uuid WAV and enqueue START STATUS
      B->>S: TCP 8767 STATUS id
      S->>B: GET /v1/audio/result/id with Bearer token
      B-->>S: WAV bytes, then server deletes file
      Note over S: Green LED, PLAY display, aplay status WAV
      S->>B: TCP 8768 TOKEN STATUS line
      B->>B: Maps STATUS ACK to DONE event
    end
    H-->>B: Final answer text
    B->>W: synthesize answer text under TTS_LOCK
    W-->>B: 48 kHz stereo WAV
    B->>B: Publish answer uuid WAV and enqueue START PLAY
    B->>S: TCP 8767 PLAY id
  end

  S->>B: GET /v1/audio/result/id with Bearer token
  B-->>S: WAV bytes, then server deletes file
  Note over S: Green LED, PLAY display, aplay reply WAV
  S->>B: TCP 8768 TOKEN PLAY line
  B->>B: Maps PLAY ACK to DONE event, clear and flush KWS
  alt session_active is true
    B->>S: TCP 8767 WHITE
    Note over B: State SESSION, session_deadline renewed by 600 s from playback end
  else session_active is false
    B->>S: TCP 8767 FOLLOWUP
    Note over B: State FOLLOWUP, 10 s deadline, red LED and followup chime
  end
```

### 5.6 Agent tools and helpers on the server

- **`say.py` (spoken progress messages during agent tool work, `server/say.py`):** Hermes executes `python3 .../server/say.py "short message"` (or directly as executable) in its terminal during a long task. Exact CLI behavior (`main(argv)` with `argparse`):
  - Positional `text` (`nargs="+"`) joined with spaces and stripped; exits with code `2` if empty or `len(text) > 300` (checks 300-char limit locally before HTTP).
  - Optional flags `--url` and `--token-file`. Base URL precedence: `--url` → `HERMES_SPEAKER_BRIDGE_URL` env (stripped, non-empty) → `http://127.0.0.1:{port}` where `port = os.environ.get("HERMES_SPEAKER_HTTP_PORT", "8765")` (default `http://127.0.0.1:8765`).
  - Token: read from `--token-file` if given, otherwise `read_or_create_token(create=False)` from `bridge_config.py` — checks `HERMES_SPEAKER_TOKEN` env, then token file (`HERMES_SPEAKER_TOKEN_FILE` or `<state_dir>/token`), **never creating a new token** when `create=False` (missing token raises `FileNotFoundError` — catch/exit non-zero).
  - Sends `POST {base}/v1/audio/say` with `Authorization: Bearer <token>`, `Content-Type: application/json`, UTF-8 body `json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")` (non-ASCII characters sent as UTF-8), `urlopen(..., timeout=60)`. Prints response body `.strip()` and returns exit `0` on success; on HTTP error prints `Bridge HTTP error <code>: ...` to stderr and exits `1`; on URL/token read error prints message and exits `1`.
  - The bridge's own agent prompt wrapper builds the exact `say` command string automatically (`say_script_path()` = `say.py` in the same directory as `speaker_audio_server.py`), prefixing `HERMES_SPEAKER_BRIDGE_URL=<url>` when it differs from `http://127.0.0.1:8765` and `HERMES_SPEAKER_TOKEN_FILE=<path>` when that env var is set on the bridge (see Section 6.4), so agent terminal calls reach the right bridge without manual setup. Because `/v1/audio/say` acquires only `TTS_LOCK` and never `HERMES_LOCK`, progress messages work **while** `ask_hermes` is still blocked waiting for the LLM turn inside `HERMES_LOCK`.
- **`speaker_volume.py` / volume helpers (`server/speaker_volume.py`):** CLI `python3 server/speaker_volume.py {0..100|auto|up|down|status}`:
  - `--speaker` / `HERMES_SPEAKER_IP` (required, exit `2` if missing); `--port` / `HERMES_SPEAKER_NOTIFY_PORT` (default `8767`); `--token-file` / `HERMES_SPEAKER_TOKEN_FILE` (else `read_or_create_token(create=False)`).
  - Numeric `0..100` → `VOLUME_SET <n>` (manual persistent volume), `auto` → `VOLUME_SET AUTO`, `up` → `VOLUME_UP`, `down` → `VOLUME_DOWN` sent over TCP 8767 (`f"{token} {command}\n"` with `shutdown(socket.SHUT_WR)` and no reply read; sleeps 0.3 s then prints `Sent ...` message, exit `0`, or exit `1` on `OSError`/`RuntimeError`).
  - `status` uses SSH rather than 8767 because TCP `STATUS <id>` on 8767 means **play status audio**, not query daemon status: runs `ssh -o ConnectTimeout=5 -o BatchMode=yes -p <port> [-i <key>] <target> "<daemon_path> STATUS"` where `--ssh-target`/`HERMES_SSH_TARGET` defaults to `root@<speaker>`, `--ssh-port`/`HERMES_SSH_PORT` default `2222`, `--ssh-key`/`HERMES_SSH_KEY`, and `--daemon-path`/`HERMES_SPEAKER_DAEMON_PATH` default `/data/hermes/hermes-control-armhf` (timeout 15 s). On the speaker itself you can also run `/data/hermes/hermes-control-armhf STATUS` directly over `/tmp/hermes-control.sock` (see [SPEAKER.md](SPEAKER.md)). Note the difference between 8767 `VOLUME <n>` (auto-volume **candidate** update via `volume-guard.sh set-auto`, applied to hardware only in `AUTO` mode) and `VOLUME_SET <n>` (explicit persistent manual volume).

### 5.7 Security posture on the wire

- All bridge↔speaker (and optional music service) sockets are **plaintext TCP/HTTP on the LAN** — there is no TLS on ports 8765–8768, 8770 or 8794/8795.
- Protection consists of:
  - shared bearer token (`TOKEN`) on HTTP endpoints (except `/healthz`) and on 8766/8767/8768;
  - source-IP allowlist `HERMES_SPEAKER_IP` on TCP `8766` and `8768` **on the server — active only when `HERMES_SPEAKER_IP` is set** (when unset, peer-IP checks are skipped and `notify_speaker` refuses to send notifications; always set `HERMES_SPEAKER_IP`);
  - bounded `readline(1024)` token/ACK line reads on 8766/8768;
  - result-ID character allowlist `[0-9A-Za-z-]` on speaker `PLAY`/`STATUS` and 32-hex regex on server GET;
  - one-shot random 128-bit result IDs (`uuid4().hex`).
- Speaker TCP **8767 does not restrict client IPs** — anyone on the network who knows the token can push audio URLs/commands to it, and a user who can read `/data/hermes/token` on the speaker has full control. Keep `/data/hermes/token` (`HERMES_TOKEN_FILE`) mode `0600` (see [SPEAKER.md](SPEAKER.md) and [SERVER.md](SERVER.md) for provisioning commands on the speaker — never run `chmod` on an NFS build checkout).

**How the token is created and shared (clean `bridge_config.py`):**

- `init_runtime()` on the server calls `TOKEN = read_or_create_token(create=True)`. Resolution order: `HERMES_SPEAKER_TOKEN` env (non-empty after strip) → token file at `HERMES_SPEAKER_TOKEN_FILE` or `<state_dir>/token` → if neither exists, generates a fresh random token via `secrets.token_urlsafe(32)` and writes it atomically-ish with `os.open(..., O_WRONLY | O_CREAT | O_EXCL, 0o600)` (if another process won creation race, next startup reads the file).
- `state_dir()` resolves to `HERMES_SPEAKER_STATE_DIR` if set, else `$XDG_DATA_HOME/hermes-l05g` if `XDG_DATA_HOME` is set, else `~/.local/share/hermes-l05g`. The token lives in `<state_dir>/token` (default `~/.local/share/hermes-l05g/token`).
- **The speaker must hold the same token string** in `/data/hermes/token` (`HERMES_TOKEN_FILE` on speaker). Server auto-generation does **not** push the token to the speaker over the network — copy it during setup over SSH per [SERVER.md](SERVER.md) (`deploy.sh` on speaker intentionally never creates or overwrites `token`, only preserves existing file and tightens mode to `0600`).
- Bind and firewall recommendations (detailed in [SECURITY.md](SECURITY.md)):
  - **Server binds all interfaces by default** (`HERMES_SPEAKER_BIND` default `"0.0.0.0"`). Set `HERMES_SPEAKER_BIND` to a specific LAN interface address (`<SERVER_IP>`, RFC 5737 documentation example `192.0.2.10`) rather than leaving `0.0.0.0` where possible. If left on `0.0.0.0`, ports 8765–8768 listen on every interface including guest/VPN interfaces, making firewall rules essential.
  - Restrict inbound TCP 8765–8768 at the host/network firewall to the speaker IP (`<SPEAKER_IP>`) — or to your trusted speaker subnet for 8765 if agents/tools on other machines need `/v1/audio/say`, `/v1/audio/query` or `/api/volumes`/`/api/volume`. If the optional music service is enabled, its HTTP port `8795` requires Bearer auth on **every** route and its raw PCM TCP port `8794` rejects non-`HERMES_SPEAKER_IP` peers by source IP (and speaker music TCP `8770` checks the token line).
  - **Never expose ports 2222 (speaker root SSH), 8765–8768, 8770, 8794 or 8795 to the Internet** or untrusted guest networks. The speaker has no `iptables`, so its Dropbear SSH on port 2222 is reachable from the entire network it joins — isolate speakers on a trusted LAN/VLAN, enforce firewall rules at the network gateway, and apply the SSH/key hardening in [UNLOCKING.md](UNLOCKING.md) and [SECURITY.md](SECURITY.md) (see [SECURITY.md](SECURITY.md) §6 for stock Chrome 86 Cast exposure and why the `install-overlay.sh` masks that close ports 8008/8009/8443 matter).
  - When Hermes gateway and bridge run on the same machine, prefer loopback for gateway calls (`HERMES_SPEAKER_GATEWAY_URL=http://127.0.0.1:8642`) and keep the gateway firewall-restricted.

---

## 6. Bridge to Hermes Agent and ASR pipeline

### 6.1 Session identity and environment variables

The bridge runs Hermes with its normal rules, memory, SOUL persona, skills, and configuration — it does **not** pass `--ignore-rules` or an isolated config.

Defaults below are verified directly in the shipped `server/speaker_audio_server.py` and `server/bridge_config.py` (full reference table in [SERVER.md](SERVER.md)):

| Environment variable | Role | Shipped code default |
|---|---|---|
| `HERMES_SPEAKER_USE_GATEWAY` | Enable warm gateway HTTP API (`== "1"`); `0` uses CLI directly | `"1"` (enabled) |
| `HERMES_SPEAKER_GATEWAY_TRANSPORT` | Gateway transport: `runs` (`/v1/runs` with `if_busy=interrupt`, poll + `/stop`) or `chat` (`/api/sessions/{id}/chat`); `runs` falls back to `chat` on HTTP 405 | `"runs"` |
| `HERMES_SPEAKER_ALLOW_CLI_FALLBACK` | Set `"1"` to allow cold CLI fallback after gateway failure (**off by default**: gateway error raises and plays error chime) | unset (`0`) |
| `HERMES_SPEAKER_SESSION_MAX_AGE_SECONDS` | Maximum age of durable cached session before rotation (`session-state.json` in state dir) | `86400` (24 h) |
| `HERMES_SPEAKER_GATEWAY_URL` | Gateway base URL (`GATEWAY_URL`, trailing `/` stripped) | `http://127.0.0.1:8642` (loopback; LAN example `http://192.0.2.10:8642` using RFC 5737 doc IP) |
| `HERMES_SPEAKER_GATEWAY_SESSION` | Dedicated API session title (`GW_SESSION_TITLE`) | `hermes-speaker-api` |
| `HERMES_SPEAKER_SESSION` | CLI session title used with `-c` (`SESSION`, only for opt-in CLI) | `hermes-speaker` |
| `HERMES_SPEAKER_LLM_TIMEOUT` | Overall `/v1/runs` deadline / `/chat` HTTP timeout in seconds (queue wait timeout for HTTP query is `LLM_TIMEOUT + 60`) | `120` |
| `HERMES_HOME` | Hermes Agent home directory (`hermes_home()` — `.env` location and CLI `cwd` base) | `~/.hermes` |
| `HERMES_SPEAKER_GATEWAY_KEY` | Direct gateway bearer key override | unset (falls through to `API_SERVER_KEY` env, then `.env` file) |
| `API_SERVER_KEY` / `HERMES_SPEAKER_GATEWAY_ENV_FILE` | Gateway bearer key env or file path | `API_SERVER_KEY` env, else read from `HERMES_SPEAKER_GATEWAY_ENV_FILE` (default `$HERMES_HOME/.env`) — never hardcode |

### 6.2 Primary path: Hermes gateway HTTP API

Implemented in `gateway_session_id()`, `gateway_request()`, and `ask_hermes_gateway()` (`server/speaker_audio_server.py`):

1. **API key (`gateway_api_key()`):** checks `HERMES_SPEAKER_GATEWAY_KEY` env (stripped), then `API_SERVER_KEY` env (stripped), and caches non-empty result in `_GW_KEY`. Otherwise reads env file `HERMES_SPEAKER_GATEWAY_ENV_FILE` (default `hermes_home() / ".env"`), extracts `API_SERVER_KEY=` (stripping quotes/whitespace, cached in `_GW_KEY`). Missing key raises `RuntimeError` (no token/key values printed) — **by default** this propagates to the queue worker which emits `ERROR` (error chime), **not** a silent CLI fallback.
2. **Durable API-owned session (`gateway_session_id` + `<state_dir>/session-state.json`):**
   - Session ID persisted in `session-state.json` with creation timestamp; rotated once older than `HERMES_SPEAKER_SESSION_MAX_AGE_SECONDS` (default `86400` s = 24 h). Never rotated on cancellation, barge-in or `/stop`.
   - Lookup via `GET /api/sessions?limit=200` and `POST /api/sessions` (`{"title": GW_SESSION_TITLE, "source": "api_server"}`); prefers `source == "api_server"` and never `local`; non-archived matches only.
3. **Primary turn (`ask_hermes_gateway_runs`):** `POST /v1/runs` with `{"input": prompt, "session_id": sid, "if_busy": "interrupt"}` (20 s POST timeout). Expected `202` with `run_id` (recorded in `ACTIVE_RUN_REF["run_id"]` under `TURN_LOCK`). Polls `GET /v1/runs/{run_id}` every `HERMES_SPEAKER_RUN_POLL_SECONDS` (`0.4` s default, interruptible) until `HERMES_SPEAKER_LLM_TIMEOUT` (`120` s default deadline):
   - `completed` → returns non-empty `output` (or `RuntimeError` if empty).
   - `cancelled`/`interrupted` → `CommandCancelled` if local `cancel_event`/epoch mismatch, else `RuntimeError`; `failed`/other → `RuntimeError` with short error string.
   - Local cancel / epoch mismatch / timeout → calls `POST /v1/runs/{run_id}/stop` asynchronously (`_stop_gateway_run_async`) and raises `CommandCancelled`/`TimeoutError`. Durable session stays intact.
   - HTTP `404` at admission: verifies with `GET /api/sessions/{sid}` (real 404 → clears `_GW_SESSION_ID` and refreshes session via `gateway_session_id(force_refresh=True)`; transient non-404 failure → interruptible sleep and retry).
   - HTTP `409` → retries up to 2 times with interruptible `1.5` s sleeps. HTTP `405` on attempt 0 → falls back to `ask_hermes_gateway_chat` (`/api/sessions/{sid}/chat` transport below).
4. **Chat transport (`ask_hermes_gateway_chat`, selected by `HERMES_SPEAKER_GATEWAY_TRANSPORT=chat` or 405 fallback):** `POST /api/sessions/{sid}/chat` with `{"message": prompt}` and timeout `HERMES_SPEAKER_LLM_TIMEOUT` (`120` s default):
   - Follows compression continuation: if response carries a new `session_id` (`eff_sid != sid`) it updates cached session state and `_GW_SESSION_ID` **without** resetting the 24 h rotation clock.
   - HTTP `404` confirms via `GET /api/sessions/{sid}` before recreating (only true 404 refreshes session; otherwise sleeps and retries).
   - HTTP `409` retries up to 2 times with interruptible `2.0` s sleeps; requires `status == "completed"` and non-empty `message.content` text.

   **Why dedicated session + `/v1/runs` matters:** sharing a session title with CLI `hermes chat -c` caused intermittent HTTP 409 and cold CLI fallbacks lasting 42–126 s. With an API-owned `api_server` session and `if_busy: "interrupt"` + `/stop` + `VOICE_EPOCH` fencing, overlapping or interrupted turns settle cleanly without deleting the durable conversation and without cold CLI spawns.

### 6.3 Fallback path: Hermes CLI subprocess

CLI subprocess execution runs **only** when `HERMES_SPEAKER_USE_GATEWAY` is `"0"` **or** when gateway failed **and** `HERMES_SPEAKER_ALLOW_CLI_FALLBACK="1"` is explicitly set (default unset → no CLI fallback on gateway failure; `ask_hermes` raises and `command_queue_worker` emits `ERROR` so the error chime plays):

```python
cwd_home = hermes_home()
cwd = str(cwd_home) if cwd_home.is_dir() else str(Path.home())
result = subprocess.run(
    [str(hermes_cli_path()), "chat", "-c", SESSION, "--create-if-missing", "-q", prompt, "--oneshot", "-Q"],
    cwd=cwd, capture_output=True, text=True, timeout=180, check=True,
)
```

- `hermes_cli_path()` (`bridge_config.py`) resolves binary path in order: `HERMES_SPEAKER_HERMES_BIN` env (if non-empty) → `shutil.which("hermes")` on `PATH` → `$HERMES_HOME/hermes-agent/.hermes/bin/hermes`. `cwd` is `$HERMES_HOME` if that directory exists, else user's home directory.
- Session name is `SESSION` (`HERMES_SPEAKER_SESSION`, clean default `hermes-speaker`), `--create-if-missing` creates it on first use, `-q` passes the full wrapped prompt, `--oneshot -Q` runs a single quiet non-interactive turn.
- Timeout is **180 s**; non-zero exit raises `CalledProcessError` (`check=True`), caught by `command_queue_worker` which reports `ERROR` back into the state machine when still current.
- Stdout cleanup: drops lines starting with `"Session "` or `"session_id:"` and joins remaining lines with `"\n"`, `.strip()`ed. Logs `LLM answered in <sec>s via CLI`.

### 6.4 Instruction wrapper prompt (eliminating "dead air" during tool work)

Every voice command is wrapped by `build_agent_prompt(transcript)` in `server/speaker_audio_server.py`:

- If `HERMES_SPEAKER_AGENT_PROMPT_FILE` is set: reads that custom template file and performs **literal string replacement** of `{transcript}` → recognized command transcript, `{say_script}` → path of `server/say.py`, and `{bridge_url}` → `local_bridge_url()`.
- Otherwise calls `default_agent_instruction(LANGUAGE, transcript, say_script_path(), bridge_url)` in `server/bridge_config.py`, which has built-in **English** and **Polish** templates selected by `LANGUAGE` (`HERMES_SPEAKER_WAKE_LANGUAGE` → `HERMES_SPEAKER_LANGUAGE` → `"pl"`). Templates are summarized faithfully in English below:

1. States this is a **confirmed voice command from the Xiaomi speaker** (confirmed by the wake word) and that the model uses its normal memory, SOUL, and skills.
2. Instructs the model to **reply in the template's language** (English in the `en` template, Polish in the `pl` template — matching configured bridge `LANGUAGE`), **naturally and briefly — at most two sentences**, with **no Markdown and no lists** (plain spoken prose for TTS).
3. **If it can answer immediately, do not send any status message.**
4. **If starting longer work or using tools, first immediately run the `say` command in the terminal** with one short, natural, concrete message about this specific task and what is being done right now — **no generic templates**. The embedded `say` command is `say_script` (`server/say.py` full path) optionally prefixed with `HERMES_SPEAKER_BRIDGE_URL=<bridge_url>` (when `bridge_url != "http://127.0.0.1:8765"`) and `HERMES_SPEAKER_TOKEN_FILE=<token_path>` (when `HERMES_SPEAKER_TOKEN_FILE` env is set on bridge), where `bridge_url = local_bridge_url()` (`HERMES_SPEAKER_BRIDGE_URL` or `http://127.0.0.1:{HTTP_PORT}` default `http://127.0.0.1:8765`).
5. During long work, use the status script **only for genuinely new, concrete progress information**; never repeat "still working".
6. **Never send the final answer through the status script**, because the voice bridge synthesizes and plays the final answer separately.
7. Appends the transcript after a `Command:` (English template) or language-equivalent command label separator.

Why this design works: `ask_hermes` is synchronous from `command_queue_worker`'s perspective (inside `process_voice_command`, holding `HERMES_LOCK`) for the whole LLM turn, which may take 10–60+ s when tools run — while the HTTP `/v1/audio/say` handler runs on its own HTTP thread without `HERMES_LOCK`. Without early spoken feedback the room hears dead air after `CHIME2`. Because the agent itself decides whether a task needs a status and calls `say.py` as its first tool action, status updates are context-aware ("Checking the living-room light state..." rather than a canned beep), synthesized immediately on `/v1/audio/say`, and played asynchronously while the agent continues working. The bridge itself generates **zero** canned or random filler phrases.

### 6.5 Locking and serialization

| Lock | Scope | Why it exists / interaction with `say.py` |
|---|---|---|
| `COMMAND_QUEUE` + `command_queue_worker` | One queue consumer thread in `main()` (plus `ensure_worker_threads()` for `/v1/audio/query`) | Serializes voice turns so at most one LLM+TTS turn executes at a time; HTTP query items (`http=True`) share the queue without touching `EVENTS` |
| `HERMES_LOCK` | Wraps `ask_hermes(command)` inside `process_voice_command` | Additional belt-and-braces serialization of LLM agent turns. `/v1/audio/say` does **not** acquire `HERMES_LOCK`, so `say.py` still works while agent turn is running |
| `TURN_LOCK` (`threading.RLock`) | Protects `VOICE_EPOCH`, `CURRENT_EXEC`, `ACTIVE_RUN_REF` and worker transition to `EVENTS`/`PLAY` | `on_voice_barge_in` bumps `VOICE_EPOCH` and sets `cancel_event` atomically; worker checks epoch right before `START`/`PLAY` so cancelled turns never play TTS |
| `COMMAND_META_LOCK` | Protects `RECENT_ACCEPTED` dedup map | Serializes dedup checks/clears across HTTP/voice submitters and barge-in reset |
| `TTS_LOCK` | Wraps `synthesize(text)` in `process_voice_command` and in `/v1/audio/say` | Serializes access to the active TTS backend (`_TTS_BACKEND`) so concurrent synthesis calls do not corrupt state or interleave audio generation. Only held during synthesis, not during HTTP fetch or speaker playback |
| `WAKE_CONN_LOCK` | Protects `WAKE_GENERATION` increments and connection-reset `engine.clear()` / `auto_volume.reset_window()` in `handle_wake_connection` | Prevents two simultaneously connecting/reconnecting socket handlers from interleaving generation assignment and buffer resets |
| `RealtimeWhisperWake.lock` | Protects audio buffer, flags, candidate state, and generation counter inside engine methods | Allows `push` (socket thread), `worker` (control loop), and `asr_worker` (ASR thread) to coordinate safely |

### 6.6 ASR model instances and decoding presets

The server loads **one shared ASR `WhisperModel`** inside `init_runtime()` (models are not loaded at module import, so tests and `--check-config` run without GPU/models):

- `LIVE_MODEL = os.environ.get("HERMES_SPEAKER_LIVE_MODEL", "large-v3-turbo")` — shipped public default is **`"large-v3-turbo"`** (matching reference production; pre-release staging script had literal default `"small"` overridden by the systemd unit).
- `LIVE_DEVICE = os.environ.get("HERMES_SPEAKER_LIVE_DEVICE", "cuda")` — default **`"cuda"`** (staging script literal default was `"cpu"`, overridden by unit).
- `LIVE_COMPUTE = os.environ.get("HERMES_SPEAKER_LIVE_COMPUTE", "int8")` — default **`"int8"`** (on Pascal GTX 1050 Ti CTranslate2 runs `int8_float32`: int8 weights with FP32 accumulation; `float16` is rejected on compute capability 6.1, and `float32` weights alone ~3.2 GB risk OOM on a 4 GB card).
- Constructed with `cpu_threads=2`. `WHISPER = LIVE_WHISPER` — **both** sliding-window transcription and final command transcription use `LIVE_WHISPER`. Concurrency is safe in the normal state flow because `RealtimeWhisperWake` runs sliding ASR in `ARMED`/`FOLLOWUP` (and IDLE/SESSION only in legacy mode) and stops preview ASR once state becomes `BUSY`, which is when final command transcription runs (plus the `generation` guard discards any overlapping stale window).
- **KWS `whisper_win` uses a completely separate `WhisperModel` instance** created inside `WhisperWinKwsWake` (`device` from `HERMES_SPEAKER_KWS_DEVICE` default `"cuda"`, `compute_type` from `HERMES_SPEAKER_KWS_COMPUTE` default `"int8"`, `cpu_threads=2`), calling `model.model.encode(...)` directly. Keeping KWS encoder calls on their own CTranslate2 instance means they never contend with or corrupt state of `transcribe()` decoder calls on the ASR instance. (`pyopen_wakeword` KWS runs on CPU TFLite and loads no Whisper model; legacy ASR-only mode uses no KWS model.)

Two **separate** preset environment variables control window ASR vs final command ASR:

| Setting | Env var | Code default | Reference production value | Where applied |
|---|---|---|---|---|
| Sliding preview windows in `RealtimeWhisperWake` | `HERMES_SPEAKER_WAKE_ASR_PRESET` | `bridge` | `bridge` (default; can be overridden) | `RealtimeWhisperWake.transcribe(pcm)` on 2.5 s / 4.0 s snapshots; always `word_timestamps=True` |
| Final command & HTTP `/query` ASR | `HERMES_SPEAKER_ASR_PRESET` | `bridge` | **`improved_prompt`** (set by Polish KWS drop-in example `90-whisper-win-kws.conf.example` / reference production drop-in) | `whisper_asr_kwargs()` in `speaker_audio_server.py` → `transcribe(path)` on saved command WAV |

Exact kwargs per preset (verified in `whisper_asr_kwargs` and `RealtimeWhisperWake.transcribe`):

In the table, `lang` means `ASR_LANGUAGE` in file ASR (`os.environ.get("HERMES_SPEAKER_ASR_LANGUAGE", LANGUAGE)` — default `"pl"` when `LANGUAGE` is `"pl"`) and `self.asr_language` (`HERMES_SPEAKER_ASR_LANGUAGE` default `self.language`) in preview `RealtimeWhisperWake` ASR:

| Preset | `language` | `beam_size` | `vad_filter` | `condition_on_previous_text` | `no_speech_threshold` | `hallucination_silence_threshold` | `initial_prompt` | `word_timestamps` |
|---|---|---|---|---|---|---|---|---|
| `bridge` | `lang` | `1` | `False` | `False` | default (not set) | default (not set) | Final/file ASR: none. Preview `RealtimeWhisperWake` windows: `self.wake_prompt_hint` (`HERMES_SPEAKER_WAKE_PROMPT_HINT`, default **`"Hermes"`**) | Preview: `True`; final file `transcribe`: not set (`False` default) |
| `improved` | `lang` | `5` | `True` | `False` | `0.6` | `1.5` | none | Preview: `True`; final: not set |
| `improved_prompt` | `lang` | `5` | `True` | `False` | `0.6` | `1.5` | `os.environ.get("HERMES_SPEAKER_ASR_PROMPT") or default_asr_prompt(lang)` (or explicit `prompt` arg in `whisper_asr_kwargs`) | Preview: `True`; final: not set |
| `beam1_vad` | `lang` | `1` | `True` | `False` | `0.6` | `1.5` | none | Preview: `True`; final: not set |

- **`whisper_pure` preview windows:** in `bridge` window preset with `endpoint_mode == "whisper_pure"`, `RealtimeWhisperWake.transcribe` additionally sets `temperature=0.0` (one greedy pass, avoiding the 6-step temperature fallback ladder on noisy windows), `no_speech_threshold=0.6` and `hallucination_silence_threshold=1.5`, and filters segments with `no_speech_prob > 0.6 and avg_logprob < -1.0` plus words below `endpoint_word_min_prob` (`0.45`). If `asr_preset` is `improved*` in `whisper_pure`, a single English warning is logged and fast `bridge` window kwargs are used for preview windows (final `HERMES_SPEAKER_ASR_PRESET` still applies to full command ASR in `speaker_audio_server.py`).
- **Clean generic `initial_prompt`:** earlier development code embedded a prompt listing private room and personal names — intentionally **not** reproduced here. Shipped `default_asr_prompt(lang)` in `bridge_config.py` returns a clean generic English prompt for `en` languages — verbatim: `"Hermes, home assistant. Lights, brightness percent, temperature, timer, lights on, lights off."` — and a clean built-in Polish smart-home prompt (no personal or place names) for Polish. Overridable via **`HERMES_SPEAKER_ASR_PROMPT`** (applies to `improved_prompt` preset only; `improved` has no `initial_prompt`). Preview fast windows use `HERMES_SPEAKER_WAKE_PROMPT_HINT` (default `"Hermes"`) instead.
- `word_timestamps=True` on preview windows costs only **~0.04 s** per 4 s window on the reference GPU while giving word timing boundaries for endpoint slicing.
- Do **not** strip Whisper's 30 s mel padding for ASR decoding (`faster-whisper` default `pad_or_trim`): experiments showed it causes hallucination loops and raises FLEURS WER from 5.15% to 21.9–40.4% (details in [KWS-RESEARCH.md](KWS-RESEARCH.md)).

### 6.7 Final command transcription and `clean_command_text`

In `main()` the bridge starts **one** queue consumer (`start_command_workers(count=1, stop_event=service_stop)`) and wires `start_command` into `RealtimeWhisperWake` as `lambda command, audio: submit_voice_command(command, audio, http=False)`. Accepted commands enter bounded `COMMAND_QUEUE` and are executed sequentially by **`command_queue_worker(stop_event=None)`** (HTTP `/v1/audio/query` submits `http=True` items onto the same queue). Each item carries `"command"`, `"audio"`, `"http"`, `"event"`, `"box"`, `"epoch"` (`_current_voice_epoch()` for voice items, `None` for HTTP) and `"cancel_event"` (`threading.Event`). Execution per item:

1. Under `TURN_LOCK`: skips stale items (`cancel_event.is_set()` or voice `epoch != VOICE_EPOCH` → `raise CommandCancelled("Superseded before start")`); otherwise sets `CURRENT_EXEC["item"] = item`.
2. If `item["audio"] is not None`: calls `transcribe_command_audio(item["audio"])` which writes `last-command.wav` to `CACHE` and **decodes via `decode_wav_float32_mono` → passes `float32` `np.ndarray` to `WHISPER.transcribe`** (PyAV-19 safe — never passes a path string to `WHISPER.transcribe`). On `CommandCancelled` re-raises immediately; on other transcription errors logs `Whisper command transcription failed; using detected command: ...` and keeps the preview `command`.
3. Cleans final text with `clean_command_text(whisper_text, LANGUAGE)` (module function; inside `RealtimeWhisperWake` instance methods use `self._clean(text)` with precompiled instance regexes from `wake_regexes(language, wake_words)`):
   - Wake-word set comes from `wake_regexes(language, wake_words=None, allow_hey_prefix=None)`: custom comma-separated `HERMES_SPEAKER_WAKE_WORDS` if provided (engine constructor reads it), else `WAKE_WORDS_PL = frozenset({"hermes", "hermesie", "hermez"})` for Polish or `WAKE_WORDS_EN = frozenset({"hermes"})` for English (`language` starting `"en"`).
   - `allow_hey_prefix` defaults to `True` for English and `False` for Polish: when True, regex body is prefixed with optional `(?:(?:hey|hei)[\s,.:-]+)?`, so English also matches phrases like `"hey hermes"` / `"hei hermes"` before stripping.
   - `clean_command_text` compiles `(wake, leading, trailing)` regexes with word boundaries and strips **at most one** leading match (`leading_re.sub("", text, count=1)`) and **at most one** trailing match (`trailing_re.sub`), trimming surrounding spaces and punctuation `" \t,.?!;:"`. Module-level `LEADING_WAKE_RE` and `TRAILING_WAKE_RE` constants remain defined with Polish defaults for backwards compatibility.
   - **Never slices at an interior wake word.** Contrast with legacy `extract_command(text)`: `extract_command` looks at `matches[-1]` and returns text *after* the last wake word (or text *before* it for explicit end). Using `extract_command` on a final transcription once truncated a 48-second command such as "explain why trigger word Hermes does not work in the kitchen" down to only the tail after the interior "Hermes". `clean_command_text` keeps every interior word intact.
4. If `normalized_words(whisper_command)` is non-empty, it **replaces** `command` with `whisper_command` (so final full-buffer transcription is authoritative over the earlier preview-window `command` string). If transcription raises or comes back empty, it falls back to the preview/fallback `command` string.
5. Re-runs `command_allowed(command)` (shared word-count/allowlist gate, `MAX_COMMAND_WORDS`, noise phrases, repetition check) after final transcription — failure raises `CommandBusy` (`Command filtered after transcription (...)`), which for a voice item emits `EVENTS ("ERROR", "")` cleanly rather than executing noise.
6. Writes `last-transcript.txt` **before** calling the agent (so a transcript survives LLM/TTS failure), runs `_invoke_turn_callable(process_voice_command, command, cancel_event, epoch)` (which calls `ask_hermes` under `HERMES_LOCK` and `synthesize` under `TTS_LOCK` with `_raise_if_turn_cancelled` checks before/after each stage so cancelled turns never synthesize or publish stale replies), writes `last-response.txt`, and then:
   - for `is_http`: reads `RESULTS/<result_id>.wav` and **unlinks** it immediately, storing bytes in `item["box"]["audio"]` (returned by HTTP `/v1/audio/query` thread);
   - for voice: under `TURN_LOCK` checks `epoch == VOICE_EPOCH` and `not cancel_event.is_set()` again (`raise CommandCancelled("Superseded right before PLAY intent")` otherwise), enqueues `("START", "PLAY")` on `EVENTS` and sends `notify_speaker(f"PLAY {result_id}")`.
7. Exception handling and `finally`:
   - `CommandCancelled` → logs `Voice turn cancelled cleanly`; **never emits `ERROR` or plays TTS**; if a `result_id` was already published for a voice item, **unlinks** its WAV from `RESULTS`; sets `box["error"]`.
   - Any other `Exception` → sets `box["error"]` and emits `EVENTS ("ERROR", "")` only if `not is_http` and epoch/cancel still current (returns engine to `SESSION`/`WHITE` or `IDLE`).
   - `finally` (always runs): clears `CURRENT_EXEC` if still this item, calls `item["event"].set()` and `q.task_done()`. `run_voice_command` is retained in `speaker_audio_server.py` only as a synchronous legacy helper and is **not** used by `main()`.

Privacy of local files (in shipped public server all under `CACHE = state_dir()` — `HERMES_SPEAKER_STATE_DIR` or `$XDG_DATA_HOME/hermes-l05g` or `~/.local/share/hermes-l05g`; `RESULTS = CACHE / "results"`; staging historically used `$HERMES_HOME/audio-cache/speaker/`):

- `last-command.wav`, `last-transcript.txt`, `last-response.txt` hold **only the latest** accepted command/answer and are overwritten on the next command.
- Normal operation keeps ambient and preview windows in RAM only; intermediate WAV dumps (`realtime-last-window.wav`, `last-armed-timeout.wav`) are written **only** when `HERMES_SPEAKER_AUDIO_DEBUG=1` (off in production).
- Server sets `os.umask(0o077)` at the start of `main()` **before** `init_runtime()` creates `state_dir()`/`results` and token file, so directories are owner-only (`0700` default & mask) and files owner-only (`0600` default & mask); `read_or_create_token` additionally passes explicit `0o600` to `os.open`. Recorded field checks confirmed ambient conversation in `IDLE`/white session is **not** archived to disk.

---

## 7. Voice interaction state machine (`RealtimeWhisperWake`)

Module: `server/realtime_whisper_wake.py` — class `RealtimeWhisperWake`. Backend-agnostic despite historical names: the parameter named `raven` is a **generic pluggable KWS detector** (can be `WhisperWinKwsWake`, `RavenWake`, or another object implementing the interface), and `raven_end` is an optional second KWS detector dedicated to endpointing (passed as `None` by `speaker_audio_server.py`).

### 7.1 Threads, queues, and what `clear()` does

| Component | Thread / cadence | Responsibilities |
|---|---|---|
| `push(mono)` | Called synchronously by socket reader thread in `handle_wake_connection` | Feeds KWS via `_feed_kws(self.raven, pcm)` (exception-safe wrapper around `raven.feed(pcm)`) when `self.state in self.kws_listen_states` (`{"IDLE","SESSION","ARMED"}` plus `"BUSY"` if `barge_in_busy`, plus `"PLAYING"` if `barge_in_playing`) and `_feed_kws(self.raven_end, pcm)` in `{"ARMED","FOLLOWUP"}` after `0.75 s` from `armed_at`; updates `last_speech_at` if chunk RMS ≥ speech threshold; updates `quiet_samples`; appends to `self.audio` ring (enforcing `audio_cap_bytes`); updates `audio_end_mono`; sets `raven_candidate` / `endpoint_candidate` / `barge_in_candidate` flags; feeds `speech_tracker` when VAD guard enabled; logs candidates. Never calls Whisper |
| `worker()` | Dedicated control thread, loops every **`0.05 s`** (`stop_event.wait(0.05)`) | Drains `EVENTS` via `process_events(now)`, runs `handle_raven_wake()`, **`handle_barge_in()`** (BUSY/opt-in PLAYING barge-in), `handle_raven_endpoint()`, `max_busy_seconds` BUSY watchdog, `whisper_last_word`/`whisper_pure` coverage+silence acceptance with `hard_end`, session-ARMED `acoustic` EOS, white `SESSION` expiry check, and legacy `deadline` handling for non-Whisper-endpoint ARMED/FOLLOWUP. Never runs Whisper |
| `asr_worker()` | Dedicated ASR thread | Takes snapshots under `lock` (2.5 s in IDLE/SESSION, 4.0 s default or adaptive overlap window in `whisper_last_word`/`whisper_pure` ARMED) when `new_audio >= 32000` bytes, records `asr_snap_bytes`/`asr_snap_at`/`asr_busy=True`, runs `self.transcribe(pcm)` **outside** the lock, then re-acquires lock and discards stale results if `generation` or `state` changed. Updates `last_word_end_mono`/`covered_until`/`pending_command` or transitions state to `BUSY` (`busy_entered_at` set) |
| `start_command(command, audio)` callback | Invoked outside `lock` by worker/ASR acceptance paths | Bridge passes `lambda command, audio: submit_voice_command(command, audio, http=False)` — enqueues onto **bounded `COMMAND_QUEUE`** consumed by the single `command_queue_worker` (no thread-per-command spawning) |

**`clear()` exact behavior** (important because reviewers compare with code):

- Under lock: increments `self.generation` (invalidates any in-flight Whisper snapshot), clears `self.audio`, sets `audio_end_mono`/`audio_start_mono`/`new_audio`/`quiet_samples` to `0`, clears `raven_candidate`, `endpoint_candidate`, `barge_in_candidate`, `pending_command`, `pending_audio`, `pending_key`, `last_words_key`, `_last_window_words`, resets `last_word_end_mono`, `last_window_end_mono`, `coverage_intervals` (empty list) and `covered_until_mono` (`0.0`), `_last_snap_mono` (`0.0`), and sets `last_speech_at = self._now()`.
- Outside lock: if `self.speech_tracker.enabled` calls `self.speech_tracker.reset()`. For `kws` in `(self.raven, self.raven_end)` (if non-None): calls `kws.flush()` **if it has a callable `flush` attribute**, otherwise calls `kws.reset()` if callable.
- **Does NOT change:** `self.state`, `self.session_active`, `self.deadline`, `self.session_deadline`, `self.armed_at`, or `self.playback_pending`. Callers set those explicitly.

Why `flush()` on `WhisperWinKwsWake` matters: `WhisperWinKwsWake.reset()` only clears cooldown lockout (`_last_event_row`) and **keeps** ring/feature history, whereas `flush()` is a **hard reset**: drains queued PCM from `_q`, clears ready/in-flight hits `_ready_hits`, zeros the 16 s ring (`_ring`), clears partial byte buffer `_partial_byte`, resets `_received = 0` and all `B`-row/history/probe indices to 0, and resets cooldown and `last_prob`. That prevents:

1. audio spoken **before** a chime/playback from being stitched together with audio **after** it into one 2.0 s window;
2. pre-chime wake audio from immediately re-triggering again after state transition;
3. chime or TTS speaker audio from seeding KWS windows used right after playback.

(`RavenWake` has only `reset()`, which constructs a fresh `Raven` instance and drops internal buffers.)

### 7.2 Pluggable KWS interface

The `raven` object contract used by `RealtimeWhisperWake`:

- `feed(pcm: bytes) -> list[str]` — accepts mono S16_LE 16 kHz bytes; returns a non-empty list (e.g. `["hermes"]` or template names) on detected hit(s), `[]` otherwise. `feed` is only called in states `{"IDLE", "SESSION", "ARMED"}`.
- `reset()` — resets detector state/cooldown (used if `flush()` missing).
- Optional `flush()` — hard reset of audio ring/queues/history/hits (preferred by `clear()` when present).
- Optional attributes `healthy` (bool, default assumed True via `getattr(self.raven, "healthy", True)` in `kws_healthy` and `/healthz` `health_status`) and `last_error` (string diagnostics on `WhisperWinKwsWake`).
- Optional float score attribute `last_score` or `last_prob` — used only to enrich log line: `push` checks `getattr(self.raven, "last_score", None)` first, falls back to `last_prob`, and prints `KWS candidate [<state>]: <names> (score=<score:.3f>)` (or omits suffix if neither is numeric). In shipped code log prefix is **`KWS candidate`** (pre-release staging logs used `"Raven candidate"` and `(logit=...)` — useful to know when reading archived field logs). Note `RealtimeWhisperWake` triggers on **any non-empty `list` returned by `feed()`** — the string labels inside the list are only for logging.

### 7.3 Production KWS backend: `WhisperWinKwsWake` (summary)

Architecture, evaluation metrics, and KWS configuration details are in [KWS-RESEARCH.md](KWS-RESEARCH.md), [WAKE-WORDS.md](WAKE-WORDS.md), and [`kws/README.md`](../kws/README.md). The released Polish linear-probe model weights (`hermes_win_linear_dyn.onnx`, `weights_folded.npz`) are **released under the MIT license** by the project owner and were **trained on a combination of real and synthetic speech** (training recordings are not redistributed). Model card: `https://huggingface.co/sorekuk/hermes-wake-pl`; companion code repository `hermes-l05g`: `https://github.com/handmade0octopus/hermes-l05g`. Runtime behavior verified in `server/whisper_win_kws_wake.py`:

- **Frontend/encoder:** dedicated `faster_whisper.WhisperModel` loading `whisper_model_path` (`large-v3-turbo` via `mobiuslabsgmbh/faster-whisper-large-v3-turbo` or local snapshot) on `cuda` with `compute_type="int8"`, `cpu_threads=2`. Uses `model.feature_extractor(seg, padding=0)` and `model.model.encode(...)` directly (encoder hidden states only, no decoder).
- **Window and step:** 80 ms ticks = 1,280 samples at 16 kHz; step `STEP_TICKS=3` ticks = **0.24 s**; window `WIN_SAMPLES = 25*1280 = 32,000` samples = **2.0 s**. For B-row `k`, tick `j = 3k`, window spans samples `[(j - 21)*1280, (j + 4)*1280)` (zero-padded outside `[0, _received)`). Mel shape `(128, 200)` → encoder output `(100, 1280)` at 20 ms/frame → **`B_k = mean(out[84:88])`** (1,280-d vector; `out[84:88]` corresponds to the 4 encoder frames of tick `j`, leaving 0.24 s of right context inside the window).
- **Temporal linear probe:** concatenates `B_{r+off}` for `offs` from config (production `[-4, -3, -2, -1, 0, 1, 2]`, 7 × 1280 = **8,960 features**; lower indices clipped at 0, upper indices guaranteed computed before scoring row `r`). A 3-seed linear ensemble is folded into one weight vector and bias; ONNX model is a single CPU linear `Gemm` (no `Sigmoid`) outputting **raw logit** `score`. Session runs on CPU with `intra_op_num_threads=1` and `inter_op_num_threads=1`.
- **Trigger & cooldown:** raw logit `>= threshold` (reference Polish model `T = 12.79725170135498` from calibration budget 0 FA/h on `calA`) and at least `cooldown_frames=9` rows (`9 × 0.24 s = 2.16 s`) since last emitted event → appends `self.label` to hits (constructor `label="hermes"` default; server `whisper_win` branch leaves default `"hermes"`) and updates `last_prob` (also exposed via `last_score` property). Module `OFFS` default in shipped `whisper_win_kws_wake.py` is `(-4, -3, -2, -1, 0, 1, 2)` (`mid7`), matching the released model; server config also defaults to `mid7` when `offs` omitted.
- **Batch parity (`encode_bs=8`):** `B` rows are encoded **only in full aligned groups of `encode_bs` rows** (default 8, `_next_b` starting at 0 and advancing in multiples of 8). Group `k0` is encoded as soon as received audio covers the end of the newest window: `_received >= (3*(k0 + encode_bs - 1) + 4) * 1280` samples. A probe row `r` is scored only once `_next_r + max_off < _next_b` (all needed `B_{r+off}` already computed). CTranslate2 `int8` GEMM kernels depend on batch size (`B=1` differs from `B=8`); aligned `B=8` groups are bit-identical to offline feature extraction, so **never change `encode_bs` without re-calibrating `threshold`**.
- **16 s ring buffer:** `_ring_cap = WIN_SAMPLES * 8 = 256,000` float32 samples = **16 s** (1 MiB of float32). Why not 4 s: a group of 8 B-rows spans window starts from `(3*k0 - 21)` to `(3*(k0+7) - 21)` ticks; from the **oldest window's first sample** to the **newest window's last required sample** is `(3*7 + 4 - (-21)) * 0.08 = 46 * 0.08 = 3.68 s` of audio history. Add TCP bursts (`read1(65536)` can deliver up to 65,536 mono bytes = 32,768 samples = **2.048 s** per push), background queue backlog, and ~0.3 s group encode time, and a 4 s ring could overwrite the oldest samples with wrapped-around future samples before `_slice_samples` reads them. A 16 s ring leaves wide margin.
- **`feed(pcm)` chunk normalization & `async_feed=True`:** `feed` splits incoming PCM into slices of at most **8,192 bytes (4,096 samples = 0.256 s)** so TCP read sizes never change group encoding behavior. `_process_pcm_locked` also buffers a trailing odd byte in `self._partial_byte` so `int16` sample alignment stays byte-exact even for odd-length chunks (and `flush()` resets `_partial_byte`). With `async_feed=True` (always set by bridge `whisper_win` branch), `feed` pushes slices into `queue.Queue(maxsize=256)` with `put_nowait` (if full, drops the oldest queued slice and retries, staying real-time rather than blocking), drains `_ready_hits`, and returns immediately — **<1 ms in the socket reader thread**. A background daemon thread named `whisper-win-kws` runs `_process_pcm` (which acquires `self.lock` and calls `_process_pcm_locked`) and appends hits to `_ready_hits` (`on_event` callback, if any, fires only on non-empty detections — bridge leaves it `None`).
- **Worker health / error ceiling (`WhisperWinKwsWake`):** `consecutive_errors` resets to `0` after any successful `_process_pcm` and increments on caught exceptions; stores `last_error` (truncated 300 chars); logs `WhisperWinKws worker error (#N): ...` on the 1st and every 50th consecutive error. Once `consecutive_errors >= max_consecutive_errors` (default **`5`** in constructor; server does not override it), worker clears `_ready_hits`, logs `WhisperWinKws stopping worker after ... consecutive errors; KWS is now UNHEALTHY and /healthz will report degraded`, and **exits its loop** → `healthy` property (`consecutive_errors < max_consecutive_errors`) becomes False → `/healthz` returns 503 `degraded: kws_unhealthy`. `encode_bs < 1` raises `ValueError` in constructor.

#### How the bridge selects and wires KWS (`build_kws_engine()` in `server/speaker_audio_server.py`)

`build_kws_engine()` reads `backend = os.environ.get("HERMES_SPEAKER_KWS_BACKEND", "").strip().lower()` and dispatches:

1. **Aliases and empty/`none`/`off` handling:**
   - Aliases `"pyopen-wakeword"`, `"tflite"`, `"hey_hermes"` normalize to `"pyopen_wakeword"`.
   - If `backend` is `""`, `"none"`, or `"off"`: if legacy `HERMES_SPEAKER_RAVEN_GATE == "1"` set backend to `"raven"`, else **return `None`** (`raven=None` → legacy Whisper-ASR wake path).

2. **`whisper_win` — project's Polish Whisper-encoder linear probe (recommended for Polish):**
   - Optional JSON config from `HERMES_SPEAKER_KWS_CONFIG` (`deploy_config.json`); `cfg = {}` if unset.
   - `onnx`: `HERMES_SPEAKER_KWS_ONNX` or `cfg["onnx"]` — **required** (raises `RuntimeError` if missing); resolved via `_resolve_onnx_path`: if `onnx` is a relative path and config file exists, resolved **relative to the config file's directory** (so shipped `deploy_config.json` with `"onnx": "hermes_win_linear_dyn.onnx"` next to the ONNX file works out of the box).
   - `threshold`: `HERMES_SPEAKER_KWS_THRESHOLD` or `cfg["threshold"]` — **required** (raises `RuntimeError` if missing), parsed as `float` (logit threshold).
   - `whisper_model_path`: `HERMES_SPEAKER_KWS_WHISPER` or `cfg["whisper_model_path"]` or default **`"mobiuslabsgmbh/faster-whisper-large-v3-turbo"`** (HF model ID — `faster-whisper` loads from local path or downloads/caches on first start; for offline air-gapped hosts pass a local snapshot directory in config/env).
   - `offs`: `HERMES_SPEAKER_KWS_OFFS` (comma-separated ints, blanks skipped) or `",".join(cfg.get("offs", [-4,-3,-2,-1,0,1,2]))` (default `mid7`).
   - `encode_bs`: `int(HERMES_SPEAKER_KWS_ENCODE_BS or cfg.get("encode_bs", 8))` — if `encode_bs != 8`, bridge prints `WARNING: HERMES_SPEAKER_KWS encode_bs=... differs from calibrated encode_bs=8; threshold parity with the released model is NOT guaranteed.` (and passes it through — **keep 8 for released weights**).
   - Constructs `WhisperWinKwsWake(onnx_p, threshold=th_p, whisper_model_path=str(wh_p), device=os.environ.get("HERMES_SPEAKER_KWS_DEVICE", "cuda"), compute_type=os.environ.get("HERMES_SPEAKER_KWS_COMPUTE", "int8"), offs=offs, async_feed=True, encode_bs=encode_bs)`.
   - Logs `WhisperWinKws KWS enabled: threshold=... offs=... async_feed=True encode_bs=...`.

3. **`pyopen_wakeword` — CPU TFLite openWakeWord-compatible KWS via `pyopen-wakeword` (zero extra GPU VRAM):**
   - Wrapper `PyOpenWakeKws` in `server/pyopen_kws_wake.py`, using `pyopen_wakeword.OpenWakeWordFeatures.from_builtin()` (bundled melspectrogram/embedding feature models — no runtime download of feature models) and `pyopen_wakeword.OpenWakeWord.from_model(model_path)`.
   - **Model path (`HERMES_SPEAKER_TFLITE_MODEL`):** if unset, or equal (case-insensitive) to `"hey_hermes"`, `"bundled"`, or `"default"`, loads bundled **`server/models/hey_hermes.tflite`**; otherwise loads path from `HERMES_SPEAKER_TFLITE_MODEL` (must exist, else `FileNotFoundError`).
   - **Default bundled model attribution:** `hey_hermes.tflite` is **Nous Research's English "Hey Hermes" model** from `NousResearch/hermes-agent` (**MIT**; upstream README notes it was trained with the openWakeWord pipeline, openWakeWord **Apache-2.0**). It is **not** trained by this project and targets English `"hey hermes"`, whereas our Polish model is WhisperWinKws (`hermes` / `hermesie` / `hermez`). License text ships alongside it in `server/models/LICENSE-hermes-agent.txt` and details in `server/models/README.md`. You can also point `HERMES_SPEAKER_TFLITE_MODEL` at any other openWakeWord-compatible `.tflite` classifier (your own custom model).
   - **Scoring & confirmation (`PyOpenWakeKws`):**
     - `threshold = float(os.environ.get("HERMES_SPEAKER_KWS_THRESHOLD", "0.6"))` — **probability threshold in `[0.0, 1.0]`** (constructor raises `ValueError` outside `[0,1]` — different scale from `whisper_win` logit threshold!).
     - `confirmation_frames = int(os.environ.get("HERMES_SPEAKER_KWS_CONFIRM_FRAMES", "3"))` (`>= 1` else `ValueError`). Input buffered byte-exact in `_pending` (keeps odd trailing byte); consumes whole `frame_bytes = frame_samples * 2` frames (`frame_samples` default `1280` = **80 ms** at 16 kHz). For each frame, processes streaming features and model scores, tracks max score in frame into `last_prob` (`last_score` property alias), and if `max_score >= threshold` increments `_streak` (else resets `_streak = 0`). When `_streak >= confirmation_frames` (default **3 consecutive 80 ms over-threshold frames ≈ 240 ms** sustained score) emits `self.label` and resets `_streak = 0`.
     - `label` defaults to `os.environ.get("HERMES_SPEAKER_KWS_LABEL", "hey_hermes")` (bridge wiring sets label default `"hey_hermes"`; constructor default `"hermes"` — string is cosmetic since bridge checks non-empty list).
     - `healthy` property returns `True` (CPU backend); `reset()` soft-resets only `_streak` (keeps rolling feature history); `flush()` clears `_streak` and `_pending` and calls `reset()` on `_features` and `_model` if they expose `reset` (clears rolling feature/prediction buffers so pre-chime audio cannot re-fire after resume — `clear()` uses this `flush()`).
     - When paired with `HERMES_SPEAKER_WAKE_LANGUAGE=en` (example drop-in `server/systemd/dropins/90-pyopen-wakeword-en.conf.example` sets `LANGUAGE`/`TTS_LANG=en`, `VOICE=emma`, backend `pyopen_wakeword`, threshold `0.6`, confirm frames `3`), the engine's text wake regex also matches `hermes` with optional `hey`/`hei` prefix — consistent with `"hey hermes"` spoken phrase.
     - Logs `pyopen-wakeword KWS enabled: model=... threshold=... confirm_frames=...`.

4. **`raven` — legacy template matching (`RavenWake`):**
   - Selected when `HERMES_SPEAKER_KWS_BACKEND=raven` (or unset/`none`/`off` with `HERMES_SPEAKER_RAVEN_GATE=1`).
   - `template_dir = Path(HERMES_SPEAKER_WAKE_TEMPLATES or str(state_dir() / "wake-templates"))`; `probability_threshold = float(HERMES_SPEAKER_RAVEN_THRESHOLD or "0.5")` (default `0.5`); `minimum_matches=1`; `keyword_name="hermes"` default; `debug` follows `HERMES_SPEAKER_AUDIO_DEBUG == "1"`. `RavenWake` imports `rhasspywake_raven` lazily (install separately if using this backend) and raises `ValueError` if no `*.wav` templates exist. Templates are personal voice recordings and are **never shipped** in this repo. Logs `Raven template KWS enabled with N templates` (pre-release log was `Raven session wake enabled with N templates`).

Any other non-empty `HERMES_SPEAKER_KWS_BACKEND` raises `RuntimeError` naming expected values (`whisper_win`, `pyopen_wakeword`, `raven` or `none`). `main()` passes the resulting object as `raven=WAKE_KWS` into `RealtimeWhisperWake` (leaves `raven_end=None`), calls `notify_speaker("IDLE")` at startup, starts `auto_volume_worker` **only** if `HERMES_AUTO_VOLUME_REMOTE=1`, starts `wake_server` and `playback_done_server` threads, and serves HTTP on `(SERVER_IP, HTTP_PORT)` until shutdown.

### 7.4 States and the `session_active` flag

`self.state` is one of exactly **six strings**: `IDLE`, `SESSION`, `ARMED`, `FOLLOWUP`, `BUSY`, `PLAYING`. In addition, `self.session_active` is a **boolean flag** ("white session membership is active") that can be True while `state` is `SESSION`, `ARMED`, `BUSY`, `PLAYING`, or `FOLLOWUP` (normally False in `FOLLOWUP`).

| `state` | Typical `session_active` | Meaning | Active detectors in this state (code-verified) | Speaker LED / display |
|---|---|---|---|---|
| `IDLE` | `False` | Ambient listening for first wake; working audio discarded on transitions | KWS `raven.feed` **if `raven` active**; ASR 2.5 s windows **only if `raven is None`** (legacy mode) | LED off, clock display (`IDLE` notify) |
| `SESSION` | `True` (normally) | White voice session window open (`session_seconds`, default 600 s = 10 min). Ordinary speech here is **not** sent to agent; next KWS wake opens red `ARMED` | KWS `raven.feed` if `raven` active; **ASR skipped** when `raven` active; legacy ASR 2.5 s windows when `raven is None` (text does not transition state from SESSION) | White LED (`48/48/48`), clock display (`SESSION` plays quiet session chime; `WHITE` is silent) |
| `ARMED` | `True` or `False` (`False` in legacy IDLE wake) | Red command capture window (`CHIME1`, `chime-armed.wav`, 20 s initial `deadline`, `armed_at` set) | KWS `raven.feed` (hits become **endpoint** candidates once `now - armed_at >= 1.5 s`); ASR windows (4.0 s base or adaptive overlap window in `whisper_last_word`/`whisper_pure` modes) every ≥1.0 s new audio for candidates and Whisper text endpoints; optional `raven_end` if configured (after 0.75 s) | Red LED, `ARMED` countdown from `now + 20` |
| `FOLLOWUP` | Normally `False` | 10 s follow-up window after `DONE` of last `PLAY`/`STATUS` when `session_active` was False (`deadline = now + 10`, `armed_at = now`, `notify("FOLLOWUP")`) | **`self.raven` KWS is NOT fed in `FOLLOWUP` in `push`** (`kws_listen_states` is `{IDLE, SESSION, ARMED}` plus opt-in `BUSY`/`PLAYING`). ASR windows with `extract_command` (wake word required). Optional `raven_end` would feed here if non-None (server sets `None`) | Red LED (speaker's `FOLLOWUP` handler sets red), `ARMED` display with +10 s target, `chime-followup.wav` |
| `BUSY` | `True` or `False` | Command accepted; single `command_queue_worker` transcribing full command, calling LLM (`/v1/runs` by default), synthesizing TTS | KWS `raven.feed` **active when `HERMES_SPEAKER_BARGE_IN_BUSY=1` (default `1`)** — wake hit after `barge_in_min_busy_seconds` (default `0.8` s) triggers `handle_barge_in()`; preview ASR **skipped** (`asr_worker` skips `BUSY`). Watchdog after `max_busy_seconds` (`HERMES_SPEAKER_MAX_BUSY_SECONDS`, default `240` s) recovers to `SESSION`/`IDLE` | Blue LED (set by `CHIME2` at acceptance; stays blue until `PLAY` unless a status `STATUS` sets green). Display `BUSY` elapsed seconds |
| `PLAYING` | `True` or `False` | One or more `PLAY`/`STATUS` playbacks outstanding (`playback_pending > 0` normally) | KWS `feed` **skipped unless opt-in `HERMES_SPEAKER_BARGE_IN_PLAYING=1`** (default `0` because no AEC on L05G mic path; if enabled, hit after 1.5 s `playing_entered_at` triggers barge-in). Preview ASR skipped | Green LED during actual `PLAY`/`STATUS` playback on speaker (`STATUS` from `say.py` also sets green on speaker), `PLAY` display animation |

### 7.5 State transition diagram (code-verified)

Arrows below trace `worker()`, `asr_worker()`, `push()`, and `process_events()` in `server/realtime_whisper_wake.py`. Labels mention `session_active` where behavior branches on that flag.

```mermaid
stateDiagram-v2
  [*] --> IDLE

  IDLE --> SESSION : KWS hit in IDLE opens white session (notify SESSION)
  IDLE --> ARMED : legacy ASR short wake only when raven is None (notify CHIME1, session_active stays False)

  SESSION --> ARMED : KWS hit in SESSION opens command input (notify CHIME1, deadline now+20)
  SESSION --> IDLE : session_deadline reached (session_active False, notify IDLE)

  ARMED --> BUSY : command accepted via KWS endpoint, Whisper endpoint, EOS/deadline, or non-session quiet ASR (notify CHIME2)
  ARMED --> SESSION : ARMED deadline while session_active and session_deadline not reached (notify WHITE)
  ARMED --> IDLE : ARMED deadline with no remaining valid session (notify IDLE)

  FOLLOWUP --> BUSY : ASR extract_command finds wake plus command and quiet_ok (notify CHIME2)
  FOLLOWUP --> IDLE : FOLLOWUP deadline timeout while not session_active (notify IDLE)
  FOLLOWUP --> SESSION : FOLLOWUP deadline while session_active and session_deadline not reached (notify WHITE)

  BUSY --> PLAYING : START event from command result PLAY or HTTP say STATUS (ignored if BUSY barge-in pending)
  BUSY --> ARMED : BUSY barge-in wake word after min age (session_active True, on_barge_in cancels run, notify CHIME1)
  BUSY --> SESSION : ERROR event or BUSY watchdog while session_active (playback_pending 0, notify WHITE)
  BUSY --> IDLE : ERROR event or BUSY watchdog while not session_active (notify IDLE)

  PLAYING --> SESSION : DONE with playback_pending now 0 while session_active (renew session, notify WHITE)
  PLAYING --> FOLLOWUP : DONE with playback_pending now 0 while not session_active (10 s window, notify FOLLOWUP)
  PLAYING --> SESSION : ERROR while session_active (playback_pending 0, renew session, notify WHITE)
  PLAYING --> IDLE : ERROR while not session_active (playback_pending 0, notify IDLE)

  IDLE --> PLAYING : START event (for example HTTP say STATUS)
  SESSION --> PLAYING : START event (for example HTTP say STATUS)
  ARMED --> PLAYING : START event (for example HTTP say STATUS)
  FOLLOWUP --> PLAYING : START event (for example HTTP say STATUS)
  PLAYING --> PLAYING : START increments playback_pending, or DONE leaves playback_pending above 0

  note right of ARMED
    session_active is an orthogonal boolean flag
    clear() plus KWS flush() runs on transitions
    KWS endpoint guard is 1.5 s from armed_at
    whisper_last_word and whisper_pure governed by covered_until plus hard_end
  end note

  note right of FOLLOWUP
    In production raven is not fed in FOLLOWUP and raven_end is None
    extract_command requires a wake word in Whisper text
  end note
```

### 7.6 Wake transitions in detail

#### A. KWS backend active (`raven is not None`, production `WhisperWinKwsWake`)

In `push`:

- `self._feed_kws(self.raven, pcm)` (wrapping `self.raven.feed(pcm)`) is called when `self.state in {"IDLE", "SESSION", "ARMED"}`. `_feed_kws` catches Python `Exception` from `feed()` so a failing KWS backend never kills the socket reader thread: on exception it increments `_kws_consecutive_errors`, records `kws_last_error` (300 chars), logs `KWS feed error (#N): ...` for first 3 and every 50th error, and returns `[]`; on success it resets `_kws_consecutive_errors = 0`.
- Non-empty `raven_matches`:
  - in `IDLE` or `SESSION`: sets `raven_candidate = True` under lock;
  - in `ARMED`: sets `endpoint_candidate = True` **only if** `now - self.armed_at >= 1.5` (1.5 s protection from `armed_at` so the chime and immediate acoustic tail do not trigger an instant self-cut);
  - logs `KWS candidate [<state>]: ...` (with `(score=...)` when `last_score` or `last_prob` is numeric).

In control loop (`handle_raven_wake`, runs every 0.05 s tick before `handle_raven_endpoint`):

- Consumes `raven_candidate` only when `state in {"IDLE", "SESSION"}`.
- **Case 1 — `state == "IDLE"` (`starting_command = False`):**
  - Sets `session_active = True`, `state = "SESSION"`, `session_deadline = now + session_seconds` (`HERMES_SPEAKER_SESSION_SECONDS`, code and reference production both **600 s**).
  - Calls `clear()` (increments generation, clears buffers, **`raven.flush()`** hard reset).
  - Sends `notify("SESSION")` → white LED + clock display + quiet `chime-session.wav`.
  - **Does not** call the agent and **does not** open red `ARMED` on the first wake.
- **Case 2 — `state == "SESSION"` (`starting_command = True`):**
  - Sets `state = "ARMED"`, `deadline = now + 20.0`, `armed_at = now` (`session_active` stays `True`; `session_deadline` unchanged for now, renewed on accept/playback).
  - Calls `clear()` (flushes KWS history so pre-chime audio cannot stitch into command capture).
  - Sets `last_word_at = now` and sends `notify("CHIME1")` → red LED, `ARMED` display countdown target `now + 20`, `chime-armed.wav`.

This is the **two-stage "Hermes → white session → Hermes → red command input" interaction**:

- First "Hermes" opens a 10-minute white LED session; ordinary background speech during that session is **not** forwarded to Hermes Agent.
- While white session is active, the next "Hermes" opens red `ARMED` with chime; user then speaks the command without repeating the wake word (though leading/trailing "Hermes" is also cleaned by `clean_command_text`).
- If a spoken second "Hermes" happens **before** the `SESSION` notification chime finishes, note that `clear()`/`flush()` wiped KWS history at wake time: `WhisperWinKwsWake` needs **2.0 s of fresh PCM** after `flush()` to form its first aligned group of 8 `B` rows (`(3*(8-1)+4)*1280 = 32,000` samples) and begin scoring rows. Because `feed` queues slices asynchronously, speaking immediately during the 0.335 s chime with zero margin can fall into the re-priming window. Users naturally speak after hearing the chime; the 1.5 s `armed_at` guard further protects `ARMED` endpointing.

`handle_raven_endpoint` (KWS cut in `ARMED`, or `FOLLOWUP` if `raven_end` used):

- Consumes `endpoint_candidate` when `state in {"ARMED", "FOLLOWUP"}`.
- Takes fresh `pcm = self._snapshot_locked(max_command_seconds)` and `fallback_command = self.pending_command`, sets `state = "BUSY"` tentatively.
- **Minimum audio guard:** if `len(pcm) < 16000` bytes (`< 0.5 s` of mono S16 audio), reverts `state` to `"ARMED"`, sets `deadline = max(deadline, now + 2.0)`, and returns `False` (no chime, keeps listening).
- Otherwise: `clear()` (flushes KWS), renews `session_deadline = now + session_seconds` if `session_active`, sends `notify("CHIME2")` (blue LED, `chime-accepted.wav`), logs `Second wake word (KWS) cut command; transcribing full utterance`, and calls `start_command(fallback_command, pcm)`.
- In production `raven_end = None` and `self.raven` is not fed in `FOLLOWUP`, so KWS endpoint cuts occur **in `ARMED`** (after 1.5 s guard); the `FOLLOWUP` branch in `handle_raven_endpoint` is reachable only if an external caller supplies `raven_end`.

#### B. Legacy Whisper ASR wake (`raven is None`, no KWS backend selected)

`asr_worker` eligibility:

- Skips snapshotting (`pcm = b""`) when `state in {"PLAYING", "BUSY"}` **or** when `state in {"IDLE", "SESSION"} and self.raven is not None`.
  - Consequence: **when KWS is enabled (`raven is not None`), `asr_worker` never transcribes in `IDLE` or `SESSION`** — KWS is the sole wake detector there. (The `"KWS candidate triggered Whisper confirmation"` print in `asr_worker` is unreachable legacy code because `raven_candidate` is only set in IDLE/SESSION where `raven is not None`, and ASR is skipped there.)
- Otherwise snapshots `seconds = 2.5` in `IDLE`/`SESSION`, `4.0` in `ARMED`/`FOLLOWUP`, when `new_audio >= 32000` bytes (**≥1.0 s** of new audio since last snapshot). Minimum byte length to proceed is `16000` if `candidate` else `32000` (≥1.0 s normally).
- `transcribe(pcm)` returns `""` immediately without calling Whisper if snapshot int16 RMS `< self.silence_rms_threshold` (`100.0` ≈ **−50.31 dBFS**). Otherwise calls `whisper.transcribe` with `self.asr_preset` (`HERMES_SPEAKER_WAKE_ASR_PRESET`, default `bridge`: `language=self.asr_language, beam_size=1, vad_filter=False, condition_on_previous_text=False, initial_prompt=self.wake_prompt_hint` (`HERMES_SPEAKER_WAKE_PROMPT_HINT` default `"Hermes"`), `word_timestamps=True`), stores `self._last_window_words = [(word, start, end), ...]`, and returns joined stripped segment text.
- After transcription, under lock: sets `asr_busy = False`; if `gen != self.generation` or `self.state != state_at_snap` or current state in `{"PLAYING", "BUSY"}`, logs `Discarded stale Whisper window` and drops result.

With `raven is None`, on non-empty text:

- **`state == "IDLE"`:**
  - Computes `words = self._words(text)` (lowercase tokens matching `WORD_RE = r"[a-ząćęłńóśźż0-9]+"`).
  - `short_wake` is True iff last word is in `self.wake_words` (`WAKE_WORDS_PL = {"hermes", "hermesie", "hermez"}` for Polish or custom `HERMES_SPEAKER_WAKE_WORDS`) **and** either `len(words) == 1` or `len(words) == 2` with first word in `self.wake_fillers` (Polish discourse particles `{"tu", "to", "a", "no"}`, or English `{"hey", "hei", "hi"}` when `self.language` starts with `"en"`).
  - On `short_wake`: sets `state = "ARMED"`, `deadline = now + 20.0`, `armed_at = now` — **`session_active` remains `False`**! After releasing lock: `clear()`, `notify("CHIME1")` (red LED + chime), logs `First wake word accepted by realtime Whisper`.
  - Longer sentences in `IDLE` (e.g. ordinary conversation merely containing the word) do not match `short_wake` and are ignored.
- **`state == "SESSION"` (only reachable in legacy mode by manual/external setting, since legacy IDLE wake does not set `session_active`):** `do_legacy_wake` is False and SESSION is not in `{"ARMED", "FOLLOWUP"}`, so **ASR text in `SESSION` causes no state transition**; `SESSION` simply expires at `session_deadline`.

#### C. `FOLLOWUP` and `extract_command` semantics (important code clarification)

Some older prose descriptions suggest `FOLLOWUP` allows commands "without wake word" or routes the next "Hermes" to red `ARMED`. **Current code does neither** — verify in `_extract_with_pattern` / `extract_command` and `push`/`asr_worker`:

- Inside `asr_worker`, `FOLLOWUP` calls `_extract_with_pattern(text, self.wake_pattern)` (module-level `extract_command(text, language="pl")` wraps the same logic using `wake_regexes(language)`). `self.wake_pattern` is compiled by `wake_regexes(self.language, self.wake_words)` with optional `hey`/`hei` prefix for English and word boundaries.
- `_extract_with_pattern` returns `None` immediately if `pattern.finditer(text)` finds **no wake word** in `text`. So in `FOLLOWUP` a wake word **is** required in Whisper's transcription.
- With matches `matches = list(pattern.finditer(text))`, let `last = matches[-1]`:
  - If `tail = text[last.end():].strip(" \t,.?!;:")` is non-empty: returns `(tail, False)` — command is text **after the last wake word**, `explicit_end = False`.
  - Otherwise (wake word at end): `before = text[:last.start()].strip(...)`. If there are **2+** wake words and text before the **first** match is empty, `before` is taken between the **first and last** match (`text[matches[0].end():last.start()]`). Returns `(before, True)` — `explicit_end = True`.
  - Concrete examples verified by unit test logic:
    - `"Hermes, what time is it"` → `("what time is it", False)`
    - `"what time is it, hermes"` → `("what time is it", True)`
    - `"Hermes, what time is it, Hermes"` → `("what time is it", True)`
    - `"Hermesie, read a poem"` → `("read a poem", False)` (variants `hermesie`, `hermez` supported)
    - `"Hermes"` alone → `("", True)` → falsy command string, ignored (stays in `FOLLOWUP` until timeout; does not open `ARMED`).
- Acceptance from `FOLLOWUP` in `asr_worker`:
  - `command` non-empty → `quiet_ok` is `True` if `explicit_end` else `self.quiet_samples >= 9600` (see definition below: **0.6 s** of accumulated samples in chunks with RMS `< 700`).
  - On `quiet_ok`: snapshots `command_audio = _snapshot_locked(max_command_seconds)`, renews `session_deadline` if `session_active`, sets `state = "BUSY"`, and after lock release runs `clear()`, `notify("CHIME2")` (blue LED + `chime-accepted.wav`, **not** back to red `ARMED`), and `start_command(command, command_audio)` — straight into command processing.
- On `FOLLOWUP` timeout (`now >= deadline`, 10 s after opening unless changed): because `session_active` is normally False, clears buffers and transitions to `IDLE` with `notify("IDLE")`.

### 7.7 Command capture, candidate tracking, and acceptance in `ARMED`

Key thresholds and constants (`__init__` and `push`):

| Parameter | Value / env var | Meaning |
|---|---|---|
| `max_command_seconds` | `HERMES_SPEAKER_MAX_COMMAND_SECONDS`, default `60.0` s | Ring cap `audio_cap_bytes = int(max_command_seconds * 32000)` (1.92 MB = 60 s mono S16) and maximum snapshot length at acceptance |
| `end_of_speech_seconds` | Constructor default `4.0` s; server env `HERMES_SPEAKER_END_OF_SPEECH_SECONDS` default `"4"` | Acoustic silence duration used by **`acoustic`** endpoint mode (and legacy acoustic branch) — in `whisper_last_word` / `whisper_pure` (default `whisper_last_word`) replaced by Whisper `last_word_end_mono` + `whisper_silence_seconds` + verified `covered_until` |
| `endpoint_mode` | `HERMES_SPEAKER_ENDPOINT_MODE`, default **`whisper_last_word`** (`whisper_pure` and `acoustic` selectable) | Selects command endpoint logic (details below) |
| `session_seconds` | Constructor default `600.0` s; server env `HERMES_SPEAKER_SESSION_SECONDS` default `"600"` — reference production **`600`** s | White session length renewed at specified activity points |
| `speech_rms_threshold` | `HERMES_SPEAKER_SPEECH_RMS`, default **`250`** int16 RMS | `20*log10(250/32768) =` **−42.35 dBFS** acoustic speech gate. Room tone documented near 70–130 RMS (~−47 to −43 dBFS). Per pushed chunk: if `rms >= 250`, sets `last_speech_at = now` (updated on every `push` regardless of state; `clear()` also resets `last_speech_at` to `now`) |
| `activity_rms_threshold` | `300.0` (class constant, **−40.77 dBFS**) | Guards updates to `pending_command` text against post-speech ASR hallucinations (see below) |
| `quiet_samples` threshold `9600` | Fixed `9600` samples = **0.6 s** at 16 kHz | In `push`, chunks with RMS `< 700` (**−33.41 dBFS**) add `len(mono)` samples to `quiet_samples` (capped at `32,000` = 2.0 s); any chunk with RMS `>= 700` resets it to `0`. Used for non-session ARMED and non-explicit `FOLLOWUP` quiet gating |
| Initial `ARMED` `deadline` | `armed_at + 20.0` s | Initial deadline; in `whisper_last_word`/`whisper_pure` the legacy `deadline` timeout block is **skipped** (`whisper_ep_armed` guard) so only verified-coverage cuts and `hard_end = armed_at + max_command_seconds` (`60` s) apply |

#### Default endpoint path (`whisper_last_word` and `whisper_pure`) — lossless with continuous coverage

When `endpoint_mode` is `whisper_last_word` (default) or `whisper_pure`, `worker()` runs the
Whisper endpoint branch for `ARMED` (regardless of `session_active` — unlike legacy acoustic
branch which required `session_active`):

1. `asr_worker` computes `last_word_end_mono` on the **capture clock** for accepted `command` words:
   for each word `(wtxt, ws, we)` in `_last_window_words` (filtered by `we <= window_dur + 1.0` etc.),
   `we_c = clamp(we, 0, window_dur)` and `cand = snap_mono - (window_dur - we_c)`; keeps the maximum
   `cand` (`best_capture_end`) and updates `last_word_end_mono = max(last_word_end_mono, best_capture_end)`
   only when it belongs to the accepted `pending_command` or same `pending_key` (rejected
   one-word candidates do not move the timer inconsistently). `last_window_end_mono` tracks snapshot
   end; **both are capture-clock timestamps**, so slow GPU inference never looks like silence.
2. **Continuous coverage (`coverage_intervals` and `covered_until_mono`):** every non-rejected window
   that completed `transcribe()` (including `<empty>` results — verified no speech words in that window)
   records capture interval `[snap_mono - len(pcm)/32000.0, snap_mono]`; adjacent intervals merge only
   across seams `<= HERMES_SPEAKER_COVERAGE_MAX_GAP_MS` (default `50` ms). `covered_until` extends from
   `last_word_end_mono` **without jumping any untranscribed blind gap** (epsilon tolerance ≤ 0.05 s at
   contact). This prevents a slow GPU window (`elapsed > 4 s` window span) from counting an untranscribed
   gap between windows as "Whisper-verified silence".
3. **Window overlap (`asr_worker`):** in `ARMED` for these two modes window length adapts to measured
   inference durations/cadence: `desired = max(4.0, max(measured_elapsed, cadence) + whisper_silence_seconds + 0.2)`,
   clamped by `max_command_seconds`/`audio_cap_bytes` — so consecutive snapshots overlap and leave no
   holes under normal GPU speeds. `_snapshot_locked` aligns length to whole 2-byte S16 samples.
4. **Cut rule (`whisper_last_word_cut_decision(..., covered_until_mono=covered_until)`):** requires
   `pending_command` non-empty, `now - last_word_end_mono >= silence_s` (`whisper_silence_seconds`,
   `HERMES_SPEAKER_ENDPOINT_SILENCE_MS/1000` default `1.0` s), and verified tail
   `covered_until - last_word_end_mono >= need_tail` (`silence_s` when VAD guard inactive; with VAD
   guard active `tail_speech` from `SpeechTailTracker` must be False for the last `silence_s` of mic
   audio; `min_verified_tail_s` overrides if explicitly set). `whisper_pure` disables VAD and per-word
   RMS gates, uses `endpoint_word_min_prob` (`0.45`), forces window preset `bridge` (`temperature=0.0`,
   `beam_size=1`) and typically uses `silence_ms=4000` in its example drop-in.
5. **Hard cap and no 20 s cut:** at `now >= hard_end` (`armed_at + max_command_seconds`) with `pending_command`
   it accepts at the max; without a candidate it cleanly times out to `SESSION`/`WHITE` (if session still
   valid) or `IDLE`. The legacy `deadline` check is skipped for `whisper_ep_armed`.
6. **Lossless handoff:** `accept_pending_command(..., trim_to_last_word=False)` snapshots the **full**
   ring audio up to the acceptance moment and passes it to `start_command` (submitted into `COMMAND_QUEUE`
   via `submit_voice_command` in `main()`), which re-transcribes the complete clip with final ASR
   (`HERMES_SPEAKER_ASR_PRESET`, e.g. `improved_prompt` with `vad_filter=True`) — trailing verified silence
   is cleaned by VAD in final ASR rather than cutting away un-transcribed post-snapshot speech. `clear()`
   resets `coverage_intervals` and `last_word_end_mono` along with audio/candidate state.

The candidate-update rules in `asr_worker` below describe the **shared candidate mechanics**
(note `whisper_pure` skips the `recent_rms < 300` gate and uses shared `command_word_count_allowed`
instead of a hardcoded ≥2-word check; `HERMES_SPEAKER_MIN_COMMAND_WORDS` default `2` and exact
`HERMES_SPEAKER_SINGLE_WORD_COMMANDS` allowlist apply):

#### Preview windows and session candidate updates (`asr_worker`)

In `ARMED` (both `session_active` True and False), every ≥1.0 s of new audio `asr_worker` transcribes the last **4.0 s** snapshot (`_last_window_words` updated with word timestamps).

If `state_now == "ARMED"`:

1. First tries `_session_endpoint_slice_locked(text, pcm)` (Whisper text endpoint — Section below). If it returns a cut, that cut wins and goes straight to `BUSY` (`endpoint_job`).
2. Otherwise computes `command = self._clean(text)` and `explicit_end = False`.
3. When `command` is non-empty:
   - **If `session_active` and `state_now == "ARMED"`:**
     - Requires **≥2 normalized words** — single-word candidates are ignored (`Ignored one-word session command candidate`).
     - Computes normalized word tuple `key`. Only considers updates when `key != self.pending_key` (text changed).
     - If `self.pending_key` was already non-empty, computes RMS of the last **1.0 s** of the preview window (`pcm[-32000:]`); if `recent_rms < activity_rms_threshold` (`300`), ignores the update (`Ignored post-speech session command candidate`). This stops Whisper text variations/hallucinations on the decaying tail or silence (e.g. subtitle-style phrases) from replacing a good candidate.
     - Otherwise stores `pending_command = command`, `pending_audio = _snapshot_locked(max_command_seconds)` (snapshot at candidate time — used only as reference/fallback, not blindly trusted at accept time), `pending_key = key`, `last_words_key = key`, `last_word_at = time.monotonic()`, and logs `Command candidate updated; waiting for last word`.
     - **Note:** `last_word_at` is recorded for diagnostics/tests, but acceptance timing uses **acoustic** `last_speech_at` (RMS-based), not Whisper result arrival wall time.
   - **If not (`session_active` False in `ARMED`):**
     - Goes to the non-explicit branch (`not explicit_end and not session_active`): requires `quiet_ok = (self.quiet_samples >= 9600)` (0.6 s of samples in chunks with RMS < 700).
     - On `quiet_ok`, immediately creates `start_job = (command, _snapshot_locked(max_command_seconds))` → `state = "BUSY"`, then after lock release `clear()`, `notify("CHIME2")`, and `start_command(command, command_audio)`.

#### Acoustic end-of-speech (`acoustic` endpoint mode / legacy branch), ASR catch-up guard, and deadlines

Control loop block runs when `self.state == "ARMED" and self.session_active`:

- `hard_end = self.armed_at + self.max_command_seconds` (default 60 s hard cap).
- Only runs when `self.pending_command` is non-empty (i.e. a ≥2-word candidate has been accepted by `asr_worker`):
  - Extends `self.deadline` within cap: `self.deadline = min(hard_end, max(self.deadline, self.last_speech_at + self.end_of_speech_seconds))`.
  - `speech_quiet = (now - self.last_speech_at) >= self.end_of_speech_seconds` (4 s since last acoustic speech chunk ≥250 RMS, **not** since Whisper returned text).
  - `asr_catching_up = self.asr_busy and (self.asr_snap_at < self.last_speech_at - 0.25)` — Whisper is currently transcribing a window whose snapshot was taken **more than 0.25 s before** the last detected speech. While True, holds acceptance so trailing words spoken at the end of the phrase can be transcribed into a candidate rather than dropped by premature cut on Whisper's wall-clock latency.
  - If `speech_quiet and not asr_catching_up`: calls `accept_pending_command(...)` → success transitions to `BUSY` (`CHIME2`).
  - Else if `now >= hard_end`: calls `accept_pending_command(...)` at the 60 s hard maximum (`Command accepted at 60s ARMED maximum`).

`accept_pending_command(reason, trim_to_last_word=False)`:

- Under lock: requires `pending_command` non-empty and `state == "ARMED"`. Takes `command = pending_command` and **`command_audio = _snapshot_locked(self.max_command_seconds)` — a fresh snapshot at acceptance moment**, explicitly avoiding stale `pending_audio` captured earlier which would cut off the final seconds of speech. Sets `state = "BUSY"`, `busy_entered_at = now`, `playback_pending` untouched here and `session_deadline = time.monotonic() + self.session_seconds` (renews session at acceptance).
- Outside lock: `clear()`, `notify("CHIME2")`, logs reason, calls `start_command(command, command_audio)` (in production wired to `submit_voice_command(..., http=False)` on the single `COMMAND_QUEUE` — if intake filter rejects/drops it, `_release_wake_state()` puts `("ERROR", "")` on `EVENTS` and `process_events` returns `ARMED`/`BUSY` cleanly to `SESSION`/`WHITE` or `IDLE` instead of getting stuck).

Generic deadline check (also in `worker()` every tick) when `state in {"ARMED", "FOLLOWUP"} and now >= self.deadline`:

- If `state == "ARMED" and session_active and pending_command`: tries `accept_pending_command("Command accepted at ARMED deadline")` (accepts at 20 s / extended deadline instead of discarding when a candidate exists).
- Otherwise timeout path: optional debug dump if `debug_path` set (`last-armed-timeout.wav` of last 10 s), `clear()`, then:
  - if `session_active and now < self.session_deadline`: `state = "SESSION"`, `notify("WHITE")` (silent white return; white session continues with its remaining `session_deadline`).
  - else: `session_active = False`, `state = "IDLE"`, `notify("IDLE")` (LED off).

**Edge case when `pending_command` stays empty:** if the user speaks only a 1-word command inside session ARMED, `pending_command` is never populated (1-word filter). Without a KWS or Whisper text endpoint cut, `self.deadline` is not extended by the `pending_command` block (stays `armed_at + 20`) and acoustic EOS auto-accept does not run; at 20 s deadline it times out back to `SESSION`/`WHITE` (or `IDLE`). Users either say natural multi-word commands or include a second "Hermes" endpoint.

#### Whisper text endpoint (`_session_endpoint_slice_locked`) vs KWS endpoint

Why two endpoint detectors in `ARMED`:

- KWS threshold `T = 12.79725170135498` is deliberately kept at the calibrated near-zero-false-alarm operating point. When "Hermes" is spoken **embedded inside continuous unpaused speech**, measured KWS logits can be **8.36** and **12.14** — below threshold, so KWS alone will not cut at that word (and lowering KWS threshold would blow the false-alarm budget).
- Meanwhile `asr_worker` is already transcribing 4 s windows with `word_timestamps=True`. Whisper reads the word from speech context even when KWS's acoustic-window score stays below its isolated-word threshold. `_session_endpoint_slice_locked(text, pcm)` cuts audio right after an embedded wake word.

Exact algorithm and guards (all must pass, otherwise returns `None` and normal capture continues):

1. **Find first non-initial wake word:** iterates `self.wake_pattern.finditer(text)` and picks the first match `m` where `text[:m.start()].strip(" \t,.?!;:")` is non-empty (there is real text **before** it). A wake word at the very beginning of the preview string is skipped (`before` empty). This runs in `ARMED` regardless of `session_active`.
2. **Minimum snapshot length:** `len(pcm) >= 32000` bytes (≥1.0 s in snapshot; 4.0 s snapshots satisfy this once enough ring audio exists).
3. **Position estimation:**
   - Fallback proportional estimate: `window_dur = len(pcm) / 32000.0`, `m_start_sec = (m.start() / len(text)) * window_dur`, `m_end_sec = (m.end() / len(text)) * window_dur`.
   - Word-timestamp refinement: collects entries `(w_word, w_start, w_end)` in `self._last_window_words` whose stripped alphanumeric lowercase word is in `self.wake_words` and `0.0 <= w_start <= w_end <= window_dur + 0.25`. Among them picks `min` by distance between relative word index `(idx + 0.5)/len(wl)` and relative character position `m.start()/len(text)` (robust to punctuation/token count drift). Replaces `m_start_sec, m_end_sec` with `max(0.0, ws), max(0.0, we)` when found.
4. **Cut position and 20 ms frame alignment:**
   - Wants cut at `m_end_sec + 0.12` s (**+120 ms margin after wake word end**) relative to the end of the snapshot window. Computes trailing bytes after that point in the snapshot: `bytes_after_cut = int(max(0.0, (window_dur - min(window_dur, m_end_sec + 0.12)) * 32000.0) // 640.0) * 640`.
   - `640 bytes` = `320 samples` at S16 mono = **20 ms** (`20 ms × 32,000 B/s = 640 B`) — rounding down to whole 640-byte units guarantees the cut offset is an exact multiple of 20 ms and always an even byte count (never splits an S16 sample).
   - Anchors inside the current ring buffer using snapshot-time ring length: `snap_end = min(len(self.audio), int(self.asr_snap_bytes) // 640 * 640)` (also aligned down to 640), `ring_end_byte = max(0, min(snap_end, snap_end - int(bytes_after_cut)))`.
5. **Position guard:** `audio_pos_sec = ring_end_byte / 32000.0` must be **≥ 1.2 s** (at least 1.2 s of ring audio since last `clear()` before the cut — rejects premature cuts and chime echo).
6. **Local RMS guard:** extracts slice `pcm[s0:s1]` around the matched wake word (`s0 = max(0, int(max(0, m_start_sec - 0.05)*32000))`, `s1 = min(len(pcm), max(s0 + 640, int(min(window_dur, m_end_sec + 0.08)*32000)))`), computes int16 RMS, and **rejects if `local_rms < 200.0`** (`200` RMS ≈ **−44.29 dBFS**). This prevents Whisper hallucinating the word "Hermes" on silence from slicing off audio.
7. **Fallback text selection:** `before_txt = self._clean(text[:m.start()])` (text before endpoint cleaned with `self.leading_wake_re` / `self.trailing_wake_re`); candidate list is non-empty values among `[before_txt, self.pending_command]`; chooses `max(cand_texts, key=word_count)` — **the candidate with the most words** (ties keep `before_txt` since Python `max` returns first on ties). Result must contain **≥1 word** (`self._words` count ≥1).
8. Returns `(fallback, command_audio, audio_pos_sec)` where `command_audio = bytes(self.audio[:ring_end_byte])` — **all audio from the start of the current ring (beginning of `ARMED` after `clear()`, up to 60 s cap) through the cut point**, not merely the 4 s preview slice.

In `asr_worker` on `endpoint_job` (and identically for KWS `handle_raven_endpoint` in its own `CHIME2` path): sets `state = "BUSY"` under lock (and renews `session_deadline` if `session_active`), then outside lock calls `clear()`, `notify("CHIME2")`, and `start_command(fallback_text, cut_audio)`. Log line reports `Endpoint wake word closed recording (Whisper text at X.XXs of ARMED audio)`.

Seam caveat documented from field testing: if the first spoken "Hermes" lands exactly on the seam of two 4 s preview windows and Whisper omits it in both, recording still closes on a later recognized wake word or after 4 s of acoustic silence (`HERMES_SPEAKER_END_OF_SPEECH_SECONDS`).

### 7.8 Playback events and white-session renewal (`process_events`)

`process_events(now)` drains all currently queued `(event, source)` tuples on each control tick (runs before KWS wake/endpoint handling in `worker()`):

| Event from `EVENTS` | Produced by | State & counters | `session_deadline` | Buffer / KWS action | Speaker notification |
|---|---|---|---|---|---|
| `("START", "PLAY")` | `command_queue_worker` right before `PLAY <id>` notify (under `TURN_LOCK` after epoch check) | `playback_pending += 1`, `state = "PLAYING"`, `playing_entered_at = now` — **unless `state == "BUSY"` with pending `barge_in_candidate` and `barge_in_busy` (ignored: `Ignored START superseded by pending BUSY barge-in`)** | If `session_active`: `now + session_seconds` (renews during blue/green stage too) | `clear()` (generation++, audio cleared, KWS `flush()`) | Bridge separately sends `PLAY <id>` → speaker green LED |
| `("START", "STATUS")` | `/v1/audio/say` HTTP handler | `playback_pending += 1`, `state = "PLAYING"`, `playing_entered_at = now` (same BUSY barge-in guard if in `BUSY` with pending barge-in) | If `session_active`: `now + session_seconds` | `clear()` | Bridge separately sends `STATUS <id>` → speaker green LED while playing status |
| `("DONE", source)` where `source` is `"PLAY"` or `"STATUS"` | `playback_done_server` on `<TOKEN> PLAY` or `<TOKEN> STATUS` | **If `playback_pending <= 0`: ignored (`Ignored stale/unsolicited DONE`).** Otherwise `playback_pending -= 1`. If still `> 0`: **stays in `PLAYING`** | Unchanged when `playback_pending > 0` | Clears only when counter reaches 0 | When counter reaches 0 and `session_active`: `SESSION` + `session_deadline = now + session_seconds` (**600 s renewed from end of playback**) + `notify("WHITE")` (silent white); when counter reaches 0 and not `session_active`: `FOLLOWUP` with `deadline = now + 10.0`, `armed_at = now` + `notify("FOLLOWUP")` |
| `("ERROR", "")` | `playback_done_server` on `<TOKEN> ERROR`, queue worker exception, or `_release_wake_state` on dropped intake | Only handled when state in `{PLAYING, BUSY, ARMED, FOLLOWUP}`: `playback_pending = 0`, `state = "SESSION"` if `session_active` else `"IDLE"` (`session_active=False` when going `IDLE`). Ignored in `IDLE`/`SESSION` | If `session_active`: `now + session_seconds` (fresh 600 s instead of dropping session on error) | `clear()` | `notify("WHITE")` if `session_active` else `notify("IDLE")` |

Additional session expiry rule in `worker()`: only when `self.state == "SESSION" and now >= self.session_deadline` → sets `session_active = False`, `state = "IDLE"`, `clear()`, `notify("IDLE")`. (While `state` is `ARMED`/`BUSY`/`PLAYING`, `SESSION` expiry is not evaluated directly, but `session_deadline` is renewed on START, accept, endpoint cuts, DONE, and ERROR so an active conversation does not expire mid-turn; timeouts in `ARMED` also check `now < session_deadline`.)

**Why wake words during playback are ignored:** in `PLAYING` and `BUSY`, `push` does not feed `self.raven` (and `raven_end` also only runs in `ARMED`/`FOLLOWUP`), and `asr_worker` skips `PLAYING`/`BUSY`. Although socket bytes still enter `self.audio` in `push`, every `START` calls `clear()` and every `DONE`/`ERROR` (when counter reaches 0) calls `clear()` + KWS `flush()`, wiping all playback-period audio and queued KWS hits. There is no acoustic echo cancellation (AEC) in the pipeline — state gating plus `flush()` is how the bridge prevents the speaker's own voice and chimes from re-triggering itself. Do not try to barge in by speaking over TTS; speak after the green playback returns to white or red feedback.

---

## 8. Notifications, LED colors, chimes, and display mapping

### 8.1 All strings sent by the bridge on TCP 8767

Emitted via `RealtimeWhisperWake.notify` (same callable as `notify_speaker`), `command_queue_worker`, `auto_volume_worker`, or `/v1/audio/say`:

| Command payload after `<TOKEN> ` | Emitted by | Speaker handler action (`control-command.sh`) | LED (`led.sh`, unless `mic-muted` forces orange) | Display via `display-control.sh` → C++ daemon | Chime / timing behavior on speaker |
|---|---|---|---|---|---|
| `SESSION` | `handle_raven_wake` from `IDLE` | `led.sh white`, `display-control.sh set CLOCK 0`, `aplay chime-session.wav` | White `48/48/48` | `DISPLAY CLOCK` (stock clock via `2→3→6` sequence, generation-cancelled) | `chime-session.wav` (0.335 s) played synchronously in handler |
| `WHITE` | `process_events` on `DONE` (when `session_active`) or `ERROR` (when `session_active`); `worker` on ARMED timeout with remaining session | `led.sh white`, `display-control.sh set CLOCK 0` (no `aplay`) | White `48/48/48` | `DISPLAY CLOCK` | Silent — **difference from `SESSION`: `WHITE` sets white LED and clock without chime** |
| `CHIME1` | `handle_raven_wake` from `SESSION`; legacy ASR wake in `IDLE` | `led.sh red`, `display-control.sh set ARMED (now + 20)`, `aplay chime-armed.wav` | Red `48/0/0` | `DISPLAY ARMED <now+20>` (countdown seconds remaining on 4 digits) | `chime-armed.wav` (0.335 s) synchronously in handler |
| `CHIME2` | `accept_pending_command`, `handle_raven_endpoint`, Whisper text `endpoint_job`, ASR `start_job` — **all** command acceptance paths in current code | `led.sh blue`, `display-control.sh set BUSY (now)`, `aplay chime-accepted.wav` | Blue `0/0/48` | `DISPLAY BUSY <now>` (elapsed seconds counter) | `chime-accepted.wav` (0.47 s) synchronously in handler. **All** acceptances emit `CHIME2` in current code (not only text-endpoint cuts) |
| `IDLE` | Startup (`main()`), session expiry, timeout without session, `ERROR` without session | `led.sh off`, `display-control.sh set CLOCK 0` | Off `0/0/0` | `DISPLAY CLOCK` | Silent |
| `FOLLOWUP` | `process_events` on `DONE` when `playback_pending == 0` and not `session_active` | `led.sh red`, `display-control.sh set ARMED (now + 10)`, `aplay chime-followup.wav` | Red `48/0/0` (note: speaker shows **red** during engine `FOLLOWUP`, same color as `ARMED`) | `DISPLAY ARMED <now+10>` (10 s countdown) | `chime-followup.wav` (0.335 s) synchronously in handler |
| `PLAY <32hex id>` | `command_queue_worker` on success (non-HTTP item) | Spawns background worker (kills previous `aplay`/worker safely); worker loops up to 3×: curl GET `/v1/audio/result/<id>` (id validated on 8767) → `aplay -D hw:0,2`; reports `PLAY` or `ERROR` on 8768; cleans matching `aplay` pidfile and `mktemp` WAV | Green `0/48/0` during worker (`led.sh green`) | `DISPLAY PLAY` (`PLAY` animation cycles digits `1 → 10 → 100 → 1000` every 0.5 s in C++ daemon) | Asynchronous handler — 8767 returns to listening immediately; green LED only indicates local worker active, completion confirmed by `aplay` exit code |
| `STATUS <32hex id>` | `/v1/audio/say` | Identical `PLAY` / `STATUS` handler branch; on success ACKs `STATUS` (which server maps to `("DONE", "STATUS")`) | Green `0/48/0` during worker | `DISPLAY PLAY` | Same async background worker and 3-attempt logic as `PLAY` |
| `VOLUME <n>` | `auto_volume_worker` **only if** `HERMES_AUTO_VOLUME_REMOTE=1` (off by default) | `volume-guard.sh set-auto "$ARG"` → `hermes-control-armhf VOLUME CANDIDATE <n>` | Unchanged by volume candidate command | Unchanged (unlike `VOLUME_SET`, `CANDIDATE` does not call `showVolume()`) | Sets `/tmp/hermes-auto-volume-target` (snapped to 10) and applies to TAS5805 **only if** `volume-state` is `AUTO` |

### 8.2 Additional 8767 commands understood by speaker (not emitted by voice engine)

These are accepted by `control-command.sh` for external tools, agent skills, or compatibility scripts:

| Command payload after token | Speaker behavior |
|---|---|
| `TIMEOUT` | Pauses chime via `music-voice.sh` gen, LED off, `DISPLAY CLOCK`, plays `chime-timeout.wav` and resumes matching voice gen (supported by speaker script; current Python engine never calls `notify("TIMEOUT")` — it sends `IDLE` or `WHITE` on timeouts) |
| `VOLUME_GET` | `hermes-control-armhf STATUS` — returns daemon single-line `STATUS` (echoed on 8767 socket) |
| `MUSIC_VOLUME_SET <n>` / `MUSIC_VOLUME_UP` / `MUSIC_VOLUME_DOWN` | `hermes-control-armhf MUSIC SET <n>` / `MUSIC UP` / `MUSIC DOWN` — music-only volume on `music-volume` file (never touches voice `manual-volume` or `volume-state`) |
| `MUTE <ARG>` | If `ARG == "TOGGLE"`: `hermes-control-armhf MUTE TOGGLE`; else `hermes-control-armhf MUTE SET <ARG>` (`SET` accepts `1`, `ON`, `on` or `0`, `OFF`, `off`) |
| `VOLUME_UP` / `VOLUME_DOWN` | `hermes-control-armhf VOLUME UP` / `VOLUME DOWN` (dial step rules in Section 9; shows `Auto` or number for 2 s on display) |
| `VOLUME_SET <n or AUTO>` | `hermes-control-armhf VOLUME SET <n or AUTO>` (persistent manual level snapped to 10, or switch to `AUTO`; shows volume on display 2 s) |
| `TEXT <seconds> <text>` | `hermes-control-armhf DISPLAY TEXT $ARG` — C++ API accepts `DISPLAY TEXT <seconds 1..60> <up to 64 chars>` and scrolls text longer than 4 characters (350 ms per step); returns to `CLOCK` on expiry |
| `DISPLAY_RAW <seconds> <m0> <m1> <m2> <m3>` | `hermes-control-armhf DISPLAY RAW $ARG` — 4 seven-segment bitmask bytes (`& 0x7f`), `seconds` in `1..60`, custom segment display with return to `CLOCK` |

LED override and C++ daemon interactions:

- `speaker/led.sh` checks (for default base dir `HERMES_BASE_DIR=/data/hermes`) the mute flag file `mic-muted` and forces `color=orange` **first**, so any `led.sh <color>` call while mic-muted sets orange (`red=48, green=16, blue=0`).
- C++ `Daemon::setLed()` writes orange when `muted()` (file `mic-muted` exists) and off (`0,0,0`) otherwise, and is only called at daemon `initialize()` and on `setMute` transitions — so C++ daemon does not stomp voice LED colors on display or volume commands. During `initialize()` LED briefly reflects mute state before next voice `notify`.
- Hardware LED PWM values are raw sysfs writes (`echo 48 > /sys/class/leds/.../brightness`), independent of TAS5805 audio gain.

For full C++ display modes, IS31FL3236 segment map, clock unlock `2→3→6` frames, and button semantics, see [DISPLAY-AND-BUTTONS.md](DISPLAY-AND-BUTTONS.md) and [SPEAKER.md](SPEAKER.md).

---

## 9. Automatic volume architecture

Automatic volume ("`AUTO`") and manual volume coexist **without fighting** because all physical gain writes go through one owner — the C++ daemon — and auto-estimators only propose candidates.

### 9.1 Single writer to hardware volume register

`speaker/src/hermes-control-daemon.cpp` owns amplifier I²C device `HERMES_AMP_I2C_DEV` (default `/dev/i2c-0`, `I2C_SLAVE_FORCE` `0x2c`) and register `0x4C` (`applyVolume`). Base directory is `HERMES_BASE_DIR` (default `/data/hermes`), temp directory `HERMES_TMP_DIR` (default `/tmp`), and local socket `HERMES_CONTROL_SOCKET` (default `/tmp/hermes-control.sock`, socket mode `0600`). Local API requests are first validated into a pure `ControlRequest` (`parseControlRequest`) before side effects, and responses are a single line starting `OK ...` or `ERR ...` (CLI binary returns exit code 0 on `OK`, 2 on `ERR`, 1 on socket I/O failure):

| Local API request | Effect in `Daemon::request` |
|---|---|
| `STATUS` / `VOLUME GET` / `VOLSTATUS` | Returns `status()` string (all public fields plus arbitration fields): `OK muted=<0/1> mode=<AUTO or N> auto_target=<N> inputs=<0/1> display=<MODE> generation=<n> source=<IDLE\|MUSIC\|VOICE> music_active=<0/1> voice=<0/1> music_volume=<n> voice_volume=<n> manual_volume=<n> voice_mode=<AUTO\|MANUAL> voice_gen=<n> dac=<n>` |
| `VOLUME UP` / `VOLUME DOWN` | If `musicAudible()` (`musicActive && !voiceActive`): adjusts `music-volume` ±10 only; otherwise voice dial step logic (below), persists state, applies arbitrated DAC, shows volume on display |
| `VOLUME RESTORE` | Applies arbitrated voice/music level (`restoreVolume()` → `applyArbitratedVolume()`) |
| `VOLUME CANDIDATE <n>` or `VOLUME AUTO <n>` | Parses `n` in `0..100`, snaps to nearest multiple of 10, writes `hermes-auto-volume-target` atomically (under `tmpDir()`). **Applies arbitrated volume to DAC only if `autoMode() && !voiceActive && !musicActive`** — never drives DAC during music or voice (double lock alongside `auto-volume-local` source gate) |
| `VOICE START` (`VOICE BEGIN`) / `VOICE END [<gen>]` | `VOICE START`: `voiceActive=true`, `++voiceGeneration`, latches `voiceDacLevel` once per voice phase. `VOICE END <gen>`: ignored if `<gen>` supplied and `!= voiceGeneration` (stale generation guard); otherwise `voiceActive=false`, resets latch `-1` and applies arbitrated volume |
| `MUSIC START [<vol>]` / `MUSIC STOP` (`MUSIC OFF`) / `MUSIC SET <v>` / `MUSIC UP` / `MUSIC DOWN` / `MUSIC STATUS` | Manage `musicActive` and `music-volume` file (default `20`, never writes `manual-volume` or `volume-state`). `applyArbitratedVolume()` also writes `$HERMES_TMP_DIR/hermes-audio-source` (`VOICE`/`MUSIC`/`IDLE`) when changed and maintains `hermes-music-active` marker (read in `initialize()` so `musicActive` survives daemon restart; tmpfs clears on reboot) |
| `VOLUME SET <n>` | Snaps `n` (`0..100`) to multiple of 10, saves `/data/hermes/manual-volume` **and** `/data/hermes/volume-state` (both persistent, mode `0600` via temp-file+rename), updates voice latch and applies **arbitrated** volume (if music is audible in `MUSIC`, voice settings update without stealing DAC from `music-volume`), shows numeric volume on display for 2 s |
| `VOLUME SET AUTO` | Saves `volume-state = AUTO` (leaves `manual-volume` intact), applies current `autoTarget()`, shows `Auto` on display for 2 s |

`autoTarget()` reads `/tmp/hermes-auto-volume-target` (tmpfs file — lost on power cycle, default fallback `50` snapped to 10 inside daemon if missing/unreadable, though local C++ auto-volume seeds and syncs its own target on startup). `manualVolume()` reads `/data/hermes/manual-volume` (fallback `60`, snapped to 10) and is **never** written by auto-volume code.

### 9.2 Production default: local C++ `auto-volume-local` on the speaker

Enabled automatically whenever executable `/data/hermes/auto-volume-local-armhf` exists — `stream-mic.sh` pipes `arecord` through it. Server default `HERMES_AUTO_VOLUME_REMOTE` is **`"0"`**, so no network messages are needed for auto-volume.

Source: `speaker/src/auto-volume-local.cpp` (`AutoVolumeLocalEstimator`).

**Signal and timing:**

- Reads chunks up to 65,536 bytes from stdin, immediately writes all bytes unchanged to stdout via `writeAll` (handles partial writes and `EINTR`) **before** doing any estimation work — PCM forwarding latency is never held back by estimation.
- Feeds bytes into `StereoChannelAccumulator` (byte-stream framer with an internal byte buffer up to `channels * 4` stride): every complete interleaved frame of `HERMES_MIC_CHANNELS` (`2` default) 32-bit samples yields one sample from channel `HERMES_MIC_CHANNEL` (`0` default, validated `0 <= channel < channels`) divided by `65536.0` — **all** samples including those completed across chunk boundaries pass through the same `addSample` counter. Accumulates **0.2 s frames of `rate_l / 5` samples** (`3,200` samples at default 16 kHz, `frame_seconds = frame_samples / rate_l`).
- Per completed frame computes `rms = sqrt(sq_sum / n)` and `abs_mean = abs(sum / n)`, and evaluates `observeFrame(rms, abs_mean, now, background)`.

**Background gating (checked locally on speaker, no server IPC):** `background` is True iff **all four** hold:

1. `volume-state` file content equals `AUTO` (`is_auto`);
2. `/data/hermes/mic-muted` does not exist (`not_muted`);
3. `/tmp/hermes-display-state` (written by C++ daemon on mode changes) starts with `"CLOCK"` (`background_display`) — excludes `ARMED`, `BUSY`, `PLAY`, `VOLUME`, `TEXT`, and `RAW` display modes (i.e. voice capture, agent busy, playback, volume changes, and text notifications);
4. **`audioSourceAllowsAuto(readTrimmed(tmp_dir + "/hermes-audio-source"))`** (`source_idle`) — content `"IDLE"` or empty string (empty = older daemon without marker file); `"MUSIC"` or `"VOICE"` returns False. Together with `resetWindow(now)` on non-background frames this prevents room/music playback from calibrating `auto_target` and resets window after music stops.

In addition, inside `observeFrame`: if frame `rms > cfg_.max_background_rms` (default **5,000** int16-equivalent RMS ≈ **−16.33 dBFS** — speaker TTS/chime leakage or loud transient), `background` is forced False. Whenever `background` is False, C++ calls `resetWindow(now)` (**clears all accumulated frame/gate/DC deques and resets `settle_start = now`**), so after playback or speech ends it waits a fresh settle period before adapting again.

**Default estimator parameters (`Config` and `main()`):**

| Parameter | Code default | Notes |
|---|---|---|
| `minimum_volume` / `maximum_volume` | **40** / **100** (from env `HERMES_AUTO_VOLUME_MIN` / `HERMES_AUTO_VOLUME_MAX` read at startup on speaker) | Bounds in 0–100 volume units (invalid/out-of-range env values fall back to 40 / 100); targets always multiples of 10. Speaker `hermes-env.sh` exports these defaults `40`/`100` |
| `floor_db` / `ceil_db` | **−60.0** / **−39.0** dBFS (from env `HERMES_AUTO_VOLUME_FLOOR_DB` / `HERMES_AUTO_VOLUME_CEIL_DB` at startup) | Calibration anchors: `floor_db` maps to `minimum_volume`, `ceil_db` maps to `maximum_volume`, linear interpolation in dBFS clamped to `[0, 1]` (speaker `hermes-env.sh` defaults `-60.0` / `-39.0`) |
| Live override file | `/data/hermes/auto-volume-config` | Text `min max floor_db ceil_db` (e.g. `40 100 -60.5 -43.3` documented as user-calibrated room/music anchors). Checked at most once per **1 s** of stream processing and applied via `updateCalibration` only if `min >= 0`, `max <= 100`, `min < max`, and `ceil_db > floor_db + 5.0` — **live tuning without restarting stream** |
| `window_seconds` / `frame_seconds` | `8.0` s / `0.2` s | Sliding window of frame dBFS values; old entries pruned by timestamp `now - 8.0` |
| `minimum_background_seconds` | `1.5` s | Requires at least `int(1.5 / 0.2) = 7` valid acoustic frames in window before estimating |
| `minimum_settle_seconds` | `6.0` s | Drops all observations during first 6 s after start or `resetWindow` (skips `arecord`/PDM DC settle and post-playback tail) |
| Gate & DC frame filters | `RMS < 5.0` → `gate_ts_`; `abs_mean > 0.45 * rms` → `dc_ts_`; else acoustic `frames_` | Near-zero digital frames and DC-biased filter-decay frames are excluded from noise floor. If total frames in window `>= 15` and non-acoustic fraction `(gate + dc) / total > 0.85`, returns no change (holds volume — **never chases a flatlined PDM line or filter step burst to max volume**) |
| Percentile statistic | **40th percentile** of acoustic frame dBFS | `idx = floor(len(ordered) * 0.4)` (clamped to last index) — robust to brief clicks/voice peaks while following sustained room sound/music |
| `update_interval` | `2.5` s | Minimum wall time between target recomputations (`last_update_`; first computation after settle is allowed immediately since `last_update_ == 0`) |
| `hysteresis_db` (field name) | `4.5` | Despite field name, compared against **`raw_target` in volume units**: `fabs(raw_target - last_target) <= 4.5` holds current target (deadband around 10-unit steps) |
| `max_step` | `20` volume units per update | Otherwise `delta = clamp(desired_step - last_target, -20, +20)`, snapped to multiple of 10 (`lround(delta/10)*10`) and clamped to `[min, max]`; emits only when `target != last_target` |

**Startup seeding and delivery to daemon:**

- At startup reads `/tmp/hermes-auto-volume-target` (if present and numeric `0..100`), seeds `last_target_` snapped/clamped (`((t + 5)/10)*10` bounded by min/max), so reconnects do not jump straight to an extreme. If file absent, seeds default min target `40` via `value_or(40)` path when syncing.
- Immediately on startup, if `volume-state` is `AUTO`, sends `VOLUME CANDIDATE <seed>` to `/tmp/hermes-control.sock` so daemon's stored target and TAS5805 register match seeded target right away.
- On each new target: calls `sendLocalNonBlocking` to `sock_path` (`HERMES_CONTROL_SOCKET` default `/tmp/hermes-control.sock`) — creates `AF_UNIX SOCK_STREAM | SOCK_NONBLOCK` socket, non-blocking `connect` (ignores `EINPROGRESS`/`EAGAIN`), `send(..., MSG_NOSIGNAL | MSG_DONTWAIT)` of `VOLUME CANDIDATE <n>\n`, closes fd. **Cannot block the PCM pipe** on daemon socket I/O. Logs `AUTO local target=<n> (<db> dBFS, rms=<rms>)` and periodic 2 s stats (`AUTO local stats ...`) on stderr (into stream log / stderr of `stream-mic.sh`).
- Receiving EOF on stdin (because `arecord` exited, e.g. on mute or `stop-wake.sh`) breaks main loop and exits with code 0 so pipeline unwinds cleanly.

### 9.3 Server-side Python fallback (`server/auto_volume.py`, opt-in)

Production disables this via `HERMES_AUTO_VOLUME_REMOTE=0` (default in `speaker_audio_server.py`). Setting `HERMES_AUTO_VOLUME_REMOTE=1` enables the legacy server-side estimator and starts the `auto_volume_worker` thread in `main()` (that thread is **not** started when remote mode is off):

- `handle_wake_connection` converts **channel 0** (`stereo[:, 0]`, hardcoded channel 0 — not `HERMES_MIC_CHANNEL`) to int16 and calls `auto_volume.observe(auto_channel, now=now, background=engine.state in {"IDLE", "SESSION"})`.
- Server wrapper env parameters (also seen in production drop-in `91-auto-volume.conf`, which sets these even though they are dormant unless remote mode is enabled):

| Env var | Server wrapper default | Class constructor default (`AutoVolumeEstimator`) |
|---|---|---|
| `HERMES_AUTO_VOLUME_MIN` | `40` | `minimum_volume=35` (rounded to multiple of 10 via `floor(v/10 + 0.5)*10` → 40 anyway) |
| `HERMES_AUTO_VOLUME_MAX` | `80` | `80` |
| `HERMES_AUTO_VOLUME_FLOOR_DB` | `-52` | `-52.0` |
| `HERMES_AUTO_VOLUME_CEIL_DB` | `-25` | `-25.0` |
| `HERMES_AUTO_VOLUME_INTERVAL` | `2.5` | `2.5` |
| `HERMES_AUTO_VOLUME_SETTLE_SECONDS` | `4.0` | `4.0` |

- Algorithm similarities: 8 s window, 0.2 s frames, 1.5 s minimum acoustic background (7 frames), rejects `RMS < 5` (`gate_ts`) and `abs(mean) > 0.45*RMS` (`dc_ts`), holds when non-acoustic share `> 0.85` once ≥15 frames, uses **40th percentile** dBFS, linear dBFS scale between floor/ceil and min/max snapped to 10, max step **±20** per update interval, updates `last_target` only on emitted change, `reset_window()` on stream connect keeps `last_target` for hysteresis.
- Differences from local C++:

| Aspect | Local C++ (`auto-volume-local`) | Python remote fallback (`auto_volume.py`) |
|---|---|---|
| Background signal | `volume-state == AUTO` + not muted + display state starts with `CLOCK` | `engine.state in {"IDLE", "SESSION"}` passed from socket handler |
| Non-background handling | `resetWindow(now)` — clears window frames and restarts settle timer | Clears only `pending` bytes and returns `None`; existing `frames` deque entries age out over 8 s; settle timer not restarted |
| Loud-transient guard (`RMS > 5000`) | Yes — treats as non-background and resets window | No — only `RMS < 5` and DC-ratio guards; relies on `background` state |
| Hysteresis | `4.5` units around `raw_target` | `7.0` units around `raw_target` (`abs(cur_raw - last_target) <= 7.0`) |
| Delivery path | Local AF_UNIX `VOLUME CANDIDATE <n>` (non-blocking) | Bounded Python queue `AUTO_VOLUME_QUEUE` (`maxsize=1`, latest-wins replacement in `queue_auto_volume`) → `auto_volume_worker` → `notify_speaker("VOLUME <target>", attempts=3, quiet=True)` over TCP 8767 → `volume-guard.sh set-auto` → `hermes-control-armhf VOLUME CANDIDATE <n>` |
| Both converge at | C++ daemon `VOLUME CANDIDATE` handler (`autoMode() && !voiceActive && !musicActive` gate before applying DAC) | Same C++ daemon `VOLUME CANDIDATE` handler — even if remote fallback is enabled, manual mode and music/voice DAC arbitration are never overridden |

### 9.4 Manual volume buttons, mute, and mode ownership

Implemented in `speaker/src/hermes-control-daemon.cpp` (`handleInput`, `volumeUp`, `volumeDown`, `setMute`):

- **Physical volume keys:** `/dev/input/event2`, `EV_KEY` code `115` (`+`) and `114` (`-`), acted on only when `event.value == 1` (initial press — autorepeat value `2` and release value `0` ignored). Step is always **10**. **While music is audible (`musicAudible()`), `+`/`−` adjust `music-volume` only** and never change voice `volume-state`, `manual-volume` or `AUTO` mode (full arbitration rules in [MUSIC-AND-VOLUME.md](MUSIC-AND-VOLUME.md)).
- **Dial model (`0 ↔ 10 ↔ ... ↔ 90 ↔ 100 ↔ AUTO`):** `AUTO` sits conceptually above `100` (position 110):
  - In `AUTO`, pressing `+` stays in `AUTO` (already top of dial) and displays `Auto`.
  - In `AUTO`, pressing `−` switches to manual **`100`** (`manual-volume=100`, `volume-state=100`, applies 100); further `−` presses step `90, 80, …, 10, 0` and stop at `0` (register `0xFF` digital mute of amplifier — distinct from microphone mute!).
  - On manual `< 100`, pressing `+` adds 10 (saves `manual-volume` and `volume-state`). On manual `100`, pressing `+` switches to `AUTO` (applies `auto_target`).
- **Manual override is a persistent mode switch, not a temporary timer:** pressing `+`/`−` (or `VOLUME_SET n`, or `VOLUME SET n`) changes `volume-state` from `AUTO` to a numeric string. From then on, both local C++ candidate updates (which still check `volume-state == "AUTO"` before even computing) and any remote `VOLUME <n>` candidates are **ignored by the hardware register** until the user returns to `AUTO` (`VOLUME_SET AUTO`, `volume-guard.sh set AUTO`, or `+` at manual 100). Because `AUTO` candidates never write `manual-volume`, the user's preferred manual level is also preserved separately.
- **Display feedback on volume:** `showVolume()` shows `"Auto"` (note capitalization in C++ `showVolume` is `"Auto"`) or the manual integer for **2 s**, then returns to `CLOCK` unless superseded by a newer display state (generation counter cancels pending transitions).
- **Main action button:** `/dev/input/event2` code `139` (input devices configurable via `HERMES_INPUT_EVENT_MUTE` / `HERMES_INPUT_EVENT_KEYS`, defaults `event0`/`event2`):
  - on press (`value == 1`): runs `night-guard.sh grant` (no explicit seconds argument → uses `HERMES_NIGHT_GRANT_SECONDS` default `1800` from `hermes-env.sh`; in default `HERMES_NIGHT_MODE=off` it returns success without affecting audio) and displays current numeric `autoTarget()` while held;
  - while held: C++ display loop extends the volume-mode expiry every tick so it does not revert mid-hold, updating digits if target changes;
  - on release (`value == 0`): shows current mode (`Auto` or manual number) for 2 s.
- **Latching physical mic-mute switch:** `/dev/input/event0`, `EV_KEY` code `116`, handles `value == 1` and `value == 0` explicitly (`setMute(event.value == 1)`; value `2` ignored):
  - The physical switch mechanically latches closed (GPIO low → `value=1`) and unlatches open (`value=0`), alternating values rather than emitting standard press/release pairs. Mapping explicit values instead of blind toggle-on-1 fixed the earlier "every second click needs double press" bug.
  - `setMute(value)` is **idempotent** (returns immediately if `value == muted()`).
  - `setMute(true)`: writes `<baseDir>/mic-muted` atomically (`0600`), calls `setLed()` (orange LED **before** touching PCM), then `stopStream()` — reads `stream.pid`; if its PID matches `stream-mic.sh`, sends `SIGKILL` to **the whole process group** `kill(-stream, SIGKILL)` and to `stream` itself (the spawned stream session has its own process group, so subshells, `arecord`, `auto-volume-local-armhf`, and `nc` are terminated together). It then also scans `/proc` and `SIGKILL`s any remaining processes whose cmdline matches `<baseDir>/stream-mic.sh` or `<baseDir>/auto-volume-local-armhf`, or `comm == "arecord"` with capture device string in cmdline (excluding daemon's own PID), and unlinks `stream.pid`. Because capture stops, remote PCM stream stops at TCP level (server logs disconnect and clears engine buffers if generation still current).
  - `setMute(false)`: unlinks `mic-muted`, sets LED off, calls `startStreamIfAllowed()` — verifies `night-guard.sh allowed` returns 0 and `control-loop.sh` PID file matches a live `control-loop.sh` process and `stream-mic.sh` is not already running, then spawns detached `stream-mic.sh` (in its own session via `setsid` in `spawnDetached`, logs to `$TMP_DIR/hermes-stream.log`) writing PID to `<baseDir>/stream.pid`. Voice state returns cleanly as speaker reconnects to 8766 (`WAKE_GENERATION` bump + `engine.clear()`). Does not play "mic back on" prompts (stock `input_service` masked).
- **Night mode status and configuration (`speaker/night-guard.sh` + `hermes-env.sh`):**
  - Default `HERMES_NIGHT_MODE` is **`off`** (from `hermes-env.sh`): `allowed()` returns `0` unconditionally → 24/7 listening, matching the reference owner's 2026-12-28 decision after KWS showed no nighttime false positives.
  - Optional schedule mode: set **`HERMES_NIGHT_MODE=schedule`** (validated to `off` or `schedule`, otherwise script exits `2`) with `HERMES_NIGHT_START_HOUR` (default `22`) and `HERMES_NIGHT_END_HOUR` (default `7`), validated integers `0..23` (`START_HOUR == END_HOUR` means never night). `allowed()` returns `0` outside night window or when `night-until` timestamp `> now`; inside night window only while a grant is still in the future.
  - `grant [seconds]` (default `HERMES_NIGHT_GRANT_SECONDS` = `1800`) writes `now + seconds` to `<baseDir>/night-until` during night hours. Action button (`event2` code `139` value `1`) invokes `grant` (30 min default exception — only that button calls `grant`; volume and mute buttons do not).
  - `night-guard.sh daemon` (started/supervised by `ensure_daemons` via `start-wake.sh`) checks every **5 s** (`sleep 5`) whether `allowed` changed and starts listening via `start-wake.sh` when gate opens or runs `stop-wake.sh` / `killall aplay` / LED off / clock display when gate closes. `start-wake.sh` and `startStreamIfAllowed()` also check `allowed` directly (details in [SPEAKER.md](SPEAKER.md)).

Compatibility wrappers (`speaker/volume-guard.sh`, `speaker/mute-guard.sh`, `speaker/display-control.sh`) forward to `hermes-control-armhf` so older scripts and docs keep working: `volume-guard.sh` supports `up`, `down`, `set <n|AUTO>`, `restore`, `set-auto <n>` (→ `VOLUME CANDIDATE`), `ensure-daemons`, `status`, `status-full`, `legacy`; `mute-guard.sh` supports `toggle`, `set <0|1>`, `status`, `status-full`, `ensure-daemon` (legacy `input` mode exits with error since C++ daemon owns inputs).

---

## 10. Reliability, design lessons, and known sharp edges

### 10.1 Non-blocking audio receive and pipeline architecture

1. **PCM socket reader never runs Whisper.** `handle_wake_connection` reads TCP chunks, reshapes/converts with NumPy (microseconds), optionally runs 10 ms WebRTC blocks, and calls `engine.push(mono)`. With `WhisperWinKwsWake(async_feed=True)`, KWS `feed()` only enqueues ≤0.256 s PCM slices into a bounded queue (drop-oldest on full) and drains ready hits in **<1 ms**.
2. **Three separate execution lanes inside `RealtimeWhisperWake`:**
   - control loop `worker()` on a strict `0.05 s` tick (events, KWS wake/endpoint flags, deadlines, acoustic EOS);
   - `asr_worker()` thread for preview Whisper calls (a 2–4 s window taking ~1.7–2.2 s GPU compute never delays a second-"Hermes" KWS cut or timeout — KWS cuts happen on the control thread directly from flags set in `push`);
   - single `command_queue_worker` thread consuming bounded `COMMAND_QUEUE` (`HERMES_SPEAKER_QUEUE_MAXSIZE` default `1`) for final full-command ASR (~3–5 s), LLM turn (`HERMES_SPEAKER_LLM_TIMEOUT` default `120` s `/v1/runs` deadline, cancellable via `cancel_event` / `VOICE_EPOCH` barge-in), TTS synthesis, publishing results via thread-safe `EVENTS` queue. `VOICE_EPOCH` increments on barge-in; worker checks `epoch == VOICE_EPOCH` and `cancel_event` before `PLAY` so interrupted turns never emit stale TTS.
3. **Two levels of generation tagging:**
   - **Connection level (`WAKE_GENERATION` + `WAKE_CONN_LOCK`):** every accepted token-valid PCM connection increments `WAKE_GENERATION` and stores `my_generation`. A reconnecting speaker immediately supersedes an older socket handler: older handler checks `my_generation != WAKE_GENERATION` after each `read1` and exits without touching engine state. Its `finally` block only calls `engine.clear()` if its generation is still current (`current`), otherwise logs `Superseded wake connection closed` — a stale dying socket can never wipe a fresh connection's audio. If current connection drops, its `finally` calls `engine.clear()` and logs `Wake microphone disconnected`.
   - **Buffer level (`self.generation` in `RealtimeWhisperWake`):** every `clear()` increments `self.generation`. `asr_worker` captures `gen` and `state_at_snap` before running Whisper outside lock; on return it discards the result unless `gen == self.generation` and `self.state == state_at_snap` and state not in `{"PLAYING", "BUSY"}`. Stale transcriptions from before a chime, endpoint cut, or playback can never write `pending_command` or start a ghost command.
4. **State-machine hygiene on transitions:**
   - All state changes that move between acoustic contexts call `clear()`, which flushes KWS (`flush()` hard reset on `WhisperWinKwsWake`) and clears ring/candidate buffers so pre-chime/pre-playback audio never concatenates with post-chime/post-playback speech.
   - `kws.feed` (via `_feed_kws`) happens **before** `self.lock` acquisition in `push` (`raven` implementations have their own internal locks and `_feed_kws` catches Python exceptions), avoiding holding engine state lock during detector bookkeeping and keeping socket reader alive on KWS errors.
   - `WhisperWinKwsWake` worker queue is bounded (`maxsize=256` pieces of ≤0.256 s = up to ~65 s worst-case capacity, dropping oldest under sustained overload so live speech never lags minutes behind real time).

### 10.2 Deployment and systemd hardening facts

Unit template `server/systemd/hermes-speaker-audio.service.in` rendered by `server/install-service.sh` (see [SERVER.md](SERVER.md)):

- User systemd service (`systemctl --user`) with linger enabled on the server account when installed with `--enable-linger` (so service runs without interactive login); `After=network-online.target hermes-gateway.service`, `Wants=network-online.target` (edit `After=` if your gateway runs under a different unit name).
- Template sets `PYTHONUNBUFFERED=1`, `HERMES_HOME`, `HERMES_SPEAKER_STATE_DIR`, `HERMES_SPEAKER_IP`, `HERMES_SPEAKER_BIND`, `HERMES_SPEAKER_GATEWAY_URL`, `HERMES_SPEAKER_LIVE_MODEL=large-v3-turbo`, `HERMES_SPEAKER_LIVE_DEVICE`, `HERMES_SPEAKER_LIVE_COMPUTE`, `HERMES_SPEAKER_SESSION_SECONDS=600`, `HERMES_SPEAKER_END_OF_SPEECH_SECONDS=4`, `HERMES_MIC_PROCESSING=0`, `HERMES_MIC_CHANNEL=0`, and `LD_LIBRARY_PATH` (rendered from the venv's NVIDIA cuBLAS/cuDNN lib dirs by `install-service.sh`). KWS backend drop-ins live in `server/systemd/dropins/`.
- `Restart=always`, `RestartSec=3`.
- **`NoNewPrivileges=true`** and **`PrivateTmp=true`**:
  - `PrivateTmp=true` gives the service a private `/tmp` mount namespace — temporary WAV uploads from `/v1/audio/query` (`NamedTemporaryFile`) and any `/tmp` files are isolated from other users and cleaned when namespace tears down. Do not place inter-process files on server `/tmp` expecting host-wide visibility.
- `LD_LIBRARY_PATH` points to the virtualenv's `nvidia/cublas/lib` and `nvidia/cudnn/lib` directories so CTranslate2 CUDA `int8` kernels find cuBLAS/cuDNN shared libraries on systems without system-wide CUDA toolkit paths (`install-service.sh` resolves these automatically; manual shell users set it themselves per [SERVER.md](SERVER.md)).
- `os.umask(0o077)` in `main()` before `init_runtime()` creates state/results directories and token file → cached transcripts, last command WAV, result WAVs, and directories are private to the service user; token creation explicitly uses mode `0o600`.
- Local inference models load from local disk paths/snapshots (`whisper_model_path` in KWS `deploy_config.json` points to local snapshot directory; copy model artifacts onto server-local storage rather than running KWS code from network mounts).
- `LD_LIBRARY_PATH`, `Environment=...` values in systemd unit are fixed at service start; use systemd drop-ins (`systemctl --user edit hermes-speaker-audio.service`) rather than editing packaged unit files.

### 10.3 Operational lessons learned the hard way

1. **Never load extra CUDA Whisper/CT2 models on the GPU while the production bridge is running.**
   - On the 4 GB GTX 1050 Ti, running bridge occupies roughly ~1.7 GB VRAM and `WhisperWinKws` adds ~0.9–1.0 GiB (`README_WIN_KWS` measurements). Loading an additional Whisper/CT2 model with `device="cuda"` while the bridge and WhisperWinKws were resident caused **`CUDA failed with error out of memory` in the KWS thread**, followed by `cudaErrorInvalidDevice`.
   - **Historical behavior vs shipped fix:** in the pre-release code, KWS then stopped detecting while `systemctl` stayed `active` and `/healthz` returned static `ok` (silent KWS death). The **shipped public bridge now detects error-raising KWS failures**: `WhisperWinKwsWake` counts consecutive worker exceptions and stops its worker after `5` consecutive errors (`healthy=False`), and `RealtimeWhisperWake` also tracks `feed()` exceptions (`kws_healthy` False after `20` consecutive `feed()` exceptions or when `raven.healthy` is False). `/healthz` then returns **HTTP 503 `degraded: kws_unhealthy` / `degraded: kws_feed_unhealthy`** instead of `ok`, and optional `server/health-watchdog.sh` restarts the user service (cooldown 180 s by default — see [SERVER.md](SERVER.md)). Python `try/except` and `healthy` flags still cannot repair an invalid CUDA context in-process, so **restart the service after a real CUDA OOM** rather than expecting recovery.
   - **Remaining blind spots:** a native CUDA call that **blocks forever without raising a Python exception** never increments `consecutive_errors` (its worker thread never returns to error handling), so in a pure native hang `healthy` may remain True and `/healthz` may still return 200. `/healthz` also never checks `BUSY`/`PLAYING` state duration — `health-watchdog.sh` only reacts to failed/`503` health checks.
   - Rule: run GPU benchmarks/model tests only with the bridge service stopped, avoid manual restarts during `BUSY` or `PLAYING` (interrupts responses and can orphan `playback_pending`; note automatic `health-watchdog.sh` restarts do not check `BUSY`/`PLAYING` either — use reasonable cron intervals and health checks), and after restarting verify:
     - logs contain `WhisperWinKws KWS enabled` (when using `whisper_win`) or the selected backend's enabled line, `Speaker audio bridge models ready` (shipped log string; staging printed `Speaker audio bridge ready`), and `Wake microphone connected` once speaker reconnects;
     - `curl -fsS http://<SERVER_IP>:8765/healthz` returns `ok` (HTTP 200, not `503 degraded`);
     - journal has no new `WhisperWinKws worker error`, `KWS feed error`, or `CUDA` errors;
     - perform one real voice wake test to confirm end-to-end detection (logs and healthz alone cannot prove KWS thread is advancing).
2. **Keep `/tmp` small-file writes bounded on the speaker.** Speaker `/tmp` is a tiny RAM tmpfs (~32 MB class). Use overwrite (`>`) for error logs instead of append, check `cmdline` before killing PIDs read from files (PID reuse protection used in `control-command.sh`, `stop-wake.sh`, `hermes-control-daemon.sh`), and use atomic write (`writeText` writes `.tmp.<pid>` then `rename` in C++ daemon) for persistent state files so hard resets do not leave half-written state (after hard resets, 0-byte `volume-state`/`manual-volume` were observed once and daemon falls back to defaults like mode 60).
3. **Why a single C++ event daemon beat shell listener loops:** earlier shell `dd | hexdump` pipelines block-buffered input events and missed clicks; separate shell pollers raced over LED/display/clock and played prompts; an orphaned `nc` leaked 1M error lines into `/tmp`. One static C++17 process reading `input_event` structs directly with `poll()` on AF_UNIX + `event0` + `event2`, one event queue, and a `displayGeneration` counter that invalidates pending timers/clock sequences eliminated flicker, clock corruption, and double-listener bugs.
4. **Audio hardware preparation order:** always stop/mask stock audio owners **before** starting `arecord`; `prepare-audio.sh` applies bind-mount masks and mixer settings (`SPK unmute=on`, restore volume register, `Audio In Source=VAD`, `pdm gain=8`). Never run Cast playback and Hermes capture simultaneously on the same PCM cards — stock `process_manager` and Cast shell fight for exclusive audio.
5. **Memory and storage stability during offline KWS training (context for repo research, not runtime bridge):** large `.npy` feature matrices on network mounts caused NFS page-cache writeback pressure interacting with VFIO pinned VM memory on a RAM-tight host (documented in [KWS-RESEARCH.md](KWS-RESEARCH.md#1214-research-infrastructure-stability-network-page-cache-vfio-pinned-ram-and-cgroup-swap)). Training scripts cache large matrices on local SSD ext4 and keep only compact models/JSON results on network storage.

### 10.4 Known sharp edges (honest code-inspection notes)

Documenting these helps operators diagnose rare hangs and avoid triggering them:

- **`PLAYING` and `playback_pending` preemption edge (reduced, still present for HTTP `say.py` overlaps):** `process_events` increments `playback_pending` on every `START` and decrements on `DONE`, and now **ignores stale `DONE` when `playback_pending <= 0`**, **ignores `START` while a `BUSY` barge-in is pending**, and resets `playback_pending = 0` on `handle_barge_in`. On the speaker, a new `PLAY` or `STATUS` still **kills the previous playback worker and `aplay`**, and a SIGTERMed worker (no TERM trap) can exit without reaching 8768. So overlapping `/v1/audio/say` requests (or a `say.py` status overlapping an already-playing reply) can still leave `playback_pending > 0` in state `PLAYING` where preview ASR is disabled and KWS only listens if `BARGE_IN_PLAYING=1`. There is **no `PLAYING` timeout** in `worker()` (only `BUSY` has a watchdog). Recovery: restart `hermes-speaker-audio.service` when quiet, or (if `BARGE_IN_PLAYING=1` and user speaks a wake phrase) barge-in. Prevention: keep `say.py` updates sparse and sequential.
- **`BUSY` watchdog and barge-in:** `BUSY` is now bounded by both barge-in (`HERMES_SPEAKER_BARGE_IN_BUSY=1`, wake hit after 0.8 s min age → `handle_barge_in` → `ARMED` with `playback_pending = 0`) and a watchdog (`HERMES_SPEAKER_MAX_BUSY_SECONDS`, default `240` s) that moves state to `SESSION` (`WHITE`) or `IDLE` (`IDLE`) and calls `clear()`. Note `clear()` clears audio/candidates/KWS but does not reset `playback_pending` (normally `0` while in `BUSY` from command acceptance; `ERROR` events and barge-in set it to `0`). A hung native call in the queue worker no longer traps the voice state in `BUSY` past `max_busy_seconds`, though restarting the service in a quiet moment is still the clean way to reclaim a wedged native TTS/ASR call.
- **Speaker lost mid-playback without ERROR:** if speaker loses power or Wi-Fi permanently during `PLAY` after fetching the WAV (and never reaches 8768 with `DONE` or `ERROR`), server remains in `PLAYING` with no ACK timeout. The bundled `server/health-watchdog.sh` only checks `/healthz` (which checks KWS health flags, not `PLAYING` duration), so it will **not** restart a bridge stuck in `PLAYING` with a healthy KWS — external log monitoring for prolonged `state=PLAYING` is needed.
- **Synchronous `notify_speaker` on control thread:** `notify_speaker` uses `timeout=5` per attempt and up to 8 attempts with 0.25 s sleeps. On a LAN host that refuses connections (`ECONNREFUSED`, e.g. while speaker `nc` is between listeners or chime is playing), retries resolve within fractions of a second. But if speaker IP becomes a **black hole** (packets dropped, connect hangs full 5 s timeout), `worker()` can block for many seconds in `notify_speaker` during chime/notify calls, delaying deadlines and `START`/`DONE` handling. Firewall/source filtering on 8767 to `<SERVER_IP>` plus reliable LAN connectivity avoids black-hole stalls.
- **Single-threaded HTTP handler blocking on `/query` vs `/say`:** `ThreadingHTTPServer` runs each HTTP request on its own thread, so `/v1/audio/query` LLM+TTS work does not block `/v1/audio/say` or `/healthz`. However, `/query` calls `process_voice_command` which acquires `HERMES_LOCK` and `TTS_LOCK` — a `/query` request competes for the **same** LLM and TTS locks as live voice commands and `say.py` (so concurrent manual `/query` tests can delay live reply synthesis or sit behind a running LLM turn). Do not run manual `/query` tests during active voice conversations.

---

## 11. Code map (verify docs against code)

Paths below are the shipped public repository paths, cross-checked against the actual files in `server/`, `speaker/`, and `docs/`. Historical pre-release staging differences (private paths, old log strings, and old literal defaults) are noted inline above where relevant. [SERVER.md](SERVER.md) and [SPEAKER.md](SPEAKER.md) are the authoritative environment variable references for server and speaker.

| File | Key classes / functions / scripts | Role in architecture |
|---|---|---|
| `server/speaker_audio_server.py` | `main`, `init_runtime`, `init_command_queue`, `start_command_workers`, `ensure_worker_threads`, `command_queue_worker`, `submit_voice_command`, `submit_http_command`, `command_allowed`, `on_voice_barge_in`, `ask_hermes_gateway_runs`, `ask_hermes_gateway_chat`, `ask_hermes_gateway`, `stop_gateway_run`, `_proxy_music_to_bridge`, `build_kws_engine`, `_resolve_onnx_path`, `health_status`, `wake_server`, `handle_wake_connection`, `playback_done_server`, `notify_speaker`, `Handler` (`do_GET`, `do_POST`, `authorized`), `_ThreadingHTTPServer`, `decode_wav_float32_mono`, `build_agent_prompt`, `transcribe`, `transcribe_command_audio`, `whisper_asr_kwargs`, `synthesize`, `publish_result`, `process_voice_command`, `--check-config` CLI flag | Ports 8765/8766/8767/8768 (plus `/api/volumes` and `/api/volume` proxy to `HERMES_MUSIC_HTTP_BASE`), token auto-generation via `read_or_create_token`, PyAV-safe float32 ASR, health-aware `/healthz`, push playback, single `COMMAND_QUEUE` + `VOICE_EPOCH` fencing, `/v1/runs` + `/chat` gateway transports (opt-in CLI fallback only), KWS backend selection (`whisper_win`, `pyopen_wakeword`, `raven`, `none`) |
| `server/bridge_config.py` | `state_dir`, `token_path`, `read_or_create_token`, `default_asr_prompt`, `default_voice`, `hermes_home`, `hermes_cli_path`, `default_agent_instruction` | Shared env/path config: token creation/lookup (`HERMES_SPEAKER_TOKEN`, `HERMES_SPEAKER_TOKEN_FILE`, `secrets.token_urlsafe(32)` at `0o600`), state dir (`HERMES_SPEAKER_STATE_DIR`), default clean ASR prompts, default voices, CLI binary lookup (`HERMES_SPEAKER_HERMES_BIN`), English/Polish agent instruction wrapper with `say.py` env prefixes |
| `server/realtime_whisper_wake.py` | `wake_regexes`, `extract_command`, `clean_command_text`, `command_word_count_allowed`, `whisper_last_word_cut_decision`, `SpeechTailTracker` (lazy `webrtcvad` or RMS fallback), `RealtimeWhisperWake` (`kws_listen_states`, `_feed_kws`, `kws_healthy`, `push`, `clear`, `process_events`, `transcribe`, `handle_raven_wake`, `handle_barge_in`, `handle_raven_endpoint`, `accept_pending_command`, `whisper_last_word`/`whisper_pure`/`acoustic` modes, `worker`, `_session_endpoint_slice_locked`, `asr_worker`, `_covered_until_for_locked`) | Full state machine (`IDLE`, `SESSION`, `ARMED`, `FOLLOWUP`, `BUSY`, `PLAYING`) with BUSY/opt-in PLAYING barge-in and `max_busy_seconds` watchdog, continuous Whisper coverage `covered_until` and lossless handoff, language-aware wake regexes and word-count allowlist, capture-clock word end tracking |
| `server/whisper_win_kws_wake.py` | `WhisperWinKwsWake` (`OFFS` default `(-4..2)`, `__init__` `max_consecutive_errors=5`, `healthy` property, `last_score` property, `_compute_b_group`, `_process_pcm_locked` `_partial_byte` handling, `_process_pcm`, `_worker_loop`, `feed`, `reset`, `flush`, `close`) | Streaming Whisper `large-v3-turbo` int8 encoder KWS with 2.0 s windows, 0.24 s step, `[84:88]` pooling, `encode_bs` aligned groups (8 calibrated), 16 s ring, raw-logit ONNX on CPU, `async_feed` bounded queue, worker health/error ceiling |
| `server/pyopen_kws_wake.py` | `PyOpenWakeKws` (`feed`, `feed_samples`, `_process_frame`, `reset`, `flush`, `close`, `healthy`, `last_score`) | CPU TFLite KWS via `pyopen-wakeword` (`OpenWakeWordFeatures` + `OpenWakeWord`); 80 ms frames, probability `threshold`, `confirmation_frames` streak, optional `flush()` hard reset |
| `server/raven_wake.py` | `RavenWake` (`_new_engine`, `reset`, `feed`) | Optional legacy template/DTW KWS (`rhasspywake_raven.Raven` lazy import, threshold `0.5` default, `minimum_matches=1`, `keyword_name` default `hermes`); `reset()` rebuilds engine; no `flush()` |
| `server/health-watchdog.sh` | POSIX sh script | Optional external `/healthz` watchdog: `curl -fsS --max-time 5`, restarts user service via `systemctl --user restart` with `HERMES_SPEAKER_WATCHDOG_COOLDOWN` (default 180 s) stamp-file cooldown |
| `server/mic_processing.py` | `WebRTCMicProcessor` | Optional 10 ms WebRTC HPF + NS + AGC preprocessing (`HERMES_MIC_PROCESSING`, off by default) |
| `server/auto_volume.py` | `AutoVolumeEstimator` (`observe`, `reset_window`, `target_for_noise_db`) | Opt-in server-side Python auto-volume estimator (`HERMES_AUTO_VOLUME_REMOTE=1` only) |
| `server/say.py` | `main` (`argparse` text, `--url`, `--token-file`) | Agent tool for spoken progress updates via `POST /v1/audio/say` (`HERMES_SPEAKER_BRIDGE_URL` / `HERMES_SPEAKER_HTTP_PORT` / token file or `HERMES_SPEAKER_TOKEN`) |
| `server/speaker_volume.py` | `send_control`, `status_via_ssh`, `main` | External volume control over TCP 8767 (`VOLUME_SET`, `VOLUME_UP`, `VOLUME_DOWN`) and SSH `STATUS` query |
| `speaker/hermes-env.sh` | sourced shell config loader | Loads optional `$BASE/hermes-speaker.conf`, exports speaker ports (`HERMES_BRIDGE_HTTP_PORT`, `HERMES_BRIDGE_PCM_PORT`, `HERMES_CONTROL_PORT`, `HERMES_CALLBACK_PORT`), `HERMES_TOKEN_FILE`, ALSA capture/playback defaults, `HERMES_MIC_GAIN`, `HERMES_NIGHT_*` (`HERMES_NIGHT_MODE=off`), and local `HERMES_AUTO_VOLUME_*` defaults (`40/100/-60.0/-39.0`) |
| `speaker/stream-mic.sh` | shell loop sourcing `hermes-env.sh` | Checks `HERMES_SERVER_IP` and token readability; writes token line then pipes `arecord` (default `hw:0,3` S32_LE 16 kHz 2ch) through `auto-volume-local-armhf` to `nc` on `HERMES_SERVER_IP`:`HERMES_BRIDGE_PCM_PORT` (default `8766`) |
| `speaker/control-loop.sh` | shell loop | Persistent BusyBox `nc` listener on TCP 8767 invoking `control-command.sh` with bounded overwrite error log |
| `speaker/control-command.sh` | `case "$COMMAND"`, `mv_pause`, `mv_resume_gen` | Token validation on 8767; LED/display/chime actions with non-fatal `music-voice.sh` hooks; `VOLUME_GET` and `MUSIC_VOLUME_*`; background `PLAY`/`STATUS` download+`aplay` worker with `WTOKEN` and `voice_gen` generation-guarded resume and `trap ... 0` cleanup + explicit `exit 0`; TCP 8768 ACK sender |
| `speaker/led.sh` | shell case on color | Writes RGB LED sysfs brightness; enforces orange whenever `mic-muted` file exists |
| `speaker/src/hermes-control-daemon.cpp` | `parseControlRequest` (`ControlRequest`), `Daemon` (`initialize`, `run`, `request`, `handleInput`, `setMute`, `stopStream`, `startStreamIfAllowed`, `volumeUp`, `volumeDown`, `applyVolume`, `restoreVolume`, `beginClock`, `processDisplay`, `setLed`) | Static C++17 daemon on `/tmp/hermes-control.sock` (`0600`), reads `event0`/`event2`, owns TAS5805 volume register `0x4C` and mute stream stop/start, drives IS31FL3236 via I²C and clock IPC |
| `speaker/src/auto-volume-local.cpp` | `AutoVolumeLocalEstimator` (`observeFrame`, `resetWindow`, `seedTarget`, `updateCalibration`), `StereoChannelAccumulator` (`push`), `main`, `sendLocalNonBlocking` | Local pass-through auto-volume in capture pipeline, channel 0 frame analysis, live config file reload, non-blocking candidate socket sends |
| `speaker/volume-guard.sh`, `speaker/mute-guard.sh`, `speaker/display-control.sh` | shell wrappers | Compatibility API forwarding to `hermes-control-armhf` |
| `speaker/music-control.sh`, `speaker/music-voice.sh`, `speaker/music-loop.sh`, `speaker/music-stream-run.sh`, `speaker/music-deferred-check.sh` | POSIX `ash` scripts on speaker | Music control on TCP `HERMES_MUSIC_CTRL_PORT` (`8770`), atomic `mkdir` locked `DEFER_START` with `hermes-music-deferred` marker, `VOICE START`/`END` hooks, local stream kill before chimes/TTS, PCM `nc` stream from server `HERMES_MUSIC_STREAM_PORT` (`8794`) — see [MUSIC-AND-VOLUME.md](MUSIC-AND-VOLUME.md) |
| `server/music_server.py` | `MusicService` (`play`, `stop`, `pause`, `resume`, `skip`, `voice_pause`, `voice_resume`, `_note_start_response`, `_worker_loop` deferred retry, `_accept_loop` source-IP allowlist, `close`), `Handler` (all routes Bearer-auth), `speaker_cmd`, `_volumes_payload` | Optional local music/radio/YouTube streaming service (HTTP `8795` Bearer-protected, PCM TCP `8794` from `HERMES_SPEAKER_IP` only) and separate music/voice `/api/volumes` + `/api/volume` API via speaker TCP `8770` — pure stdlib + `bridge_config` |
| `server/music.py` | `main` (`play`, `stop`, `pause`, `resume`, `skip`, `status`, `volume`, `radios`, `--json`) | Stdlib HTTP CLI for music playback and `target: "music"` volume control (`HERMES_MUSIC_HTTP_BASE`) |
| `speaker/start-wake.sh`, `speaker/stop-wake.sh`, `speaker/prepare-audio.sh`, `speaker/stock-services.sh`, `speaker/night-guard.sh`, `speaker/hermes-control-daemon.sh` | startup/supervisor scripts | Audio prep, stock service bind-mask application, process lifecycle with `cmdline` checks, daemon supervision (`PING` readiness check), disabled night-gate compatibility |
| `kws/` (final window KWS training/export/eval and `asr_eval/` scripts) | Whisper window KWS training/eval scripts and ASR benchmark scripts | Research provenance, threshold calibration, parity tests, ASR WER/latency harness — see [KWS-RESEARCH.md](KWS-RESEARCH.md) and [`kws/README.md`](../kws/README.md) |

---

## 12. Further reading

- [SERVER.md](SERVER.md) — complete server environment variable reference, systemd unit setup, and service operations.
- [MUSIC-AND-VOLUME.md](MUSIC-AND-VOLUME.md) — music streaming, separate music/voice volume arbitration, `music_server.py` HTTP API and `music.py` CLI, deferred-start protocol.
- [SPEAKER.md](SPEAKER.md) — speaker filesystem layout, scripts, cross-compilation, deployment, and rollback.
- [WAKE-WORDS.md](WAKE-WORDS.md) — selecting/configuring wake-word backends, deploying `WhisperWinKws`, and downloading model artifacts (`https://huggingface.co/sorekuk/hermes-wake-pl`).
- [KWS-RESEARCH.md](KWS-RESEARCH.md) — full research retrospective, failed experiments, and benchmark numbers behind the KWS and ASR choices.
- [DISPLAY-AND-BUTTONS.md](DISPLAY-AND-BUTTONS.md) — display segments, stock clock IPC, buttons, and mute.
- [UNLOCKING.md](UNLOCKING.md) and [SECURITY.md](SECURITY.md) — unlocking/root persistence, SSH hardening, token management, and firewall rules.

### Research and unlock acknowledgements

The project credits prior rooting research as references only (no GPL or proprietary scripts/binaries are copied into this MIT code repository): `duhow/xiaoai-patch` (GPL-3.0, including L05G UART pinout references and Cast/audio research discussions), `sh4tteredd/xiaoai-patch` (GPL-3.0, L09G UART/overlay/SSH research), `cotofledo/l09g-cortana` (MIT, L09G ALSA/assistant coexistence ideas), and `BigFai/Xiaomi-L05G-Firmware` (reference partition dump information). See [UNLOCKING.md](UNLOCKING.md) for specific links and procedures.
