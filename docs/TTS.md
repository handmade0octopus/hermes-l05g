# Text-to-speech (TTS): recommended default and alternatives

**Wilga TTS is our recommended default** — small, fast on CPU, natural Polish voices, and
works out of the box with a single `pip install`. **It is recommended, not mandatory.**

If you want different licences (e.g. MIT/Apache/CC0-style voice terms for commercial
deployments), a different voice character, or an external TTS service you already run,
the bridge has three built-in TTS backends selected with `HERMES_SPEAKER_TTS_BACKEND`:

| Backend (`HERMES_SPEAKER_TTS_BACKEND`) | What it runs | Extra Python dependency needed? |
|---|---|---|
| `wilga` *(default, recommended)* | **Wilga TTS** in-process via the `wilga` pip package | `wilga` (in `server/requirements.txt`) |
| `command` | Any **external local TTS CLI** you configure (Piper, eSpeak NG, our Chatterbox adapter, etc.) — spawned via `subprocess.run` list with **no shell** | None in bridge venv (`wilga` can be omitted) — external TTS lives in its own venv/binary |
| `http` | Any **OpenAI-compatible TTS HTTP server** (`POST .../v1/audio/speech` with `response_format: "wav"`), e.g. Kokoro-FastAPI | None in bridge venv — only stdlib `urllib` + numpy |

In every case the bridge converts TTS audio into **48 kHz stereo S16_LE WAV**, which the
speaker plays on its `hw:0,2` ALSA output. Every spoken output of the bridge — final
answers, `/v1/audio/query` replies and `say.py` spoken status messages from the agent —
uses the active TTS backend automatically.

> **License distinction (important):** the Polish wake-word model and bridge code are
> MIT. The recommended default **Wilga TTS** is a separate third-party speech synthesizer
> licensed **CC BY-NC 4.0 (non-commercial)**. Choosing a different TTS engine below changes
> only the TTS component — see `THIRD_PARTY.md`.

---

## 1. Recommended default: Wilga TTS (`wilga`)

- **Package:** `wilga` on PyPI (CC BY-NC 4.0, non-commercial); models at
  <https://huggingface.co/lion-ai/wilga>.
- **Why recommended for home use:** tiny model (~24 MB ONNX per language per upstream
  card), runs on CPU without any GPU contention with Whisper ASR/KWS, requires no
  separate server or Docker container, and speaks Polish naturally out of the box.
- **Voices:**
  - Polish (`pl`): `dorota`, `marta`, `zosia`, `nela`, `tomasz`, `kuba`, `jerzy`
    (bridge default: `marta`; set `HERMES_SPEAKER_VOICE` to change).
  - English (`en`): `emma`, `henry`, `james` (bridge default: `emma` when language is `en`).
- **Environment variables:**
  - `HERMES_SPEAKER_TTS_BACKEND` = `wilga` *(default if unset)*
  - `HERMES_SPEAKER_TTS_LANG` = `pl` or `en` *(defaults to wake language `HERMES_SPEAKER_WAKE_LANGUAGE`)*
  - `HERMES_SPEAKER_VOICE` = voice name
  - `HERMES_SPEAKER_TTS_THREADS` = CPU threads for synthesis (default `2`)
- **Output conversion:** matches production bit-for-bit — Wilga outputs 24 kHz mono float32,
  which `WilgaTtsBackend` converts by 2× sample repeat to 48 kHz and duplicates to stereo S16.
- `wilga` is **lazy-imported only when this backend is selected** — when you use `command`
  or `http`, the bridge never imports `wilga`.

---

## 2. How `command` and `http` backends work

### `command` backend

Set `HERMES_SPEAKER_TTS_COMMAND` to a command template. It is parsed with
`shlex.split()` and executed via `subprocess.run(argv, ...)` **without `shell=True`**:

- Placeholders replaced **literally per argument token**:
  - `{out_wav}` — path where the command must write its output WAV file (**use this**).
  - `{text_file}` — path to a temporary UTF-8 file containing the text to speak.
  - `{text}` — the text itself as a single argv element.
- If **neither `{text}` nor `{text_file}`** appears in the template, the bridge pipes
  the text to the command's **standard input (stdin)** as UTF-8.
- **Shell injection safety:** because no shell is ever invoked and `text` is only passed
  via stdin or a single argv element / temp file content, text containing `$(...)`,
  backticks, quotes or `;` is treated as plain text — never executed as shell commands.
  This is covered by automated canary tests (`server/tests/test_tts_backends.py`).
- **Output format flexibility:** whatever standard uncompressed PCM WAV the command
  writes (16 kHz, 22.05 kHz, 24 kHz, 44.1 kHz, 48 kHz; 8/16/32-bit; mono or stereo), the
  bridge reads it with stdlib `wave`, resamples to 48 kHz and converts to stereo S16.
  For stereo TTS output, left and right channels are preserved independently.
- Errors (non-zero exit code with stderr tail, timeout, missing binary, empty/missing
  output WAV, or non-WAV bytes) raise a clear `RuntimeError` logged by the bridge and
  surfaced cleanly to `/v1/audio/say` / voice-command handlers.
- **Process-per-call model:** each utterance starts one short-lived external process.
  That keeps memory bounded and avoids background leaks. Slower-loading neural models
  (like multi-GB PyTorch models on Chatterbox) may add model-load time on every call —
  for such models prefer running a persistent server with the **`http` backend** (or
  write a tiny persistent local CLI wrapper daemon — see notes below).

Environment variables:
- `HERMES_SPEAKER_TTS_COMMAND` *(required for `command`)*
- `HERMES_SPEAKER_TTS_COMMAND_TIMEOUT` (or `HERMES_SPEAKER_TTS_TIMEOUT`) — seconds, default `60`.

### `http` backend (OpenAI-compatible TTS)

Set `HERMES_SPEAKER_TTS_BACKEND=http` and `HERMES_SPEAKER_TTS_URL` to an endpoint such as
`http://127.0.0.1:8880/v1/audio/speech`. Bridge sends `POST` JSON:

```json
{"input": "Text to speak", "voice": "af_heart", "response_format": "wav"}
```

- `model` key is included only if `HERMES_SPEAKER_TTS_MODEL` is set (many OpenAI-compatible
  servers pick a default model when omitted).
- `speed` key is included if `HERMES_SPEAKER_TTS_SPEED` is set (float).
- `Authorization: Bearer <key>` is sent if `HERMES_SPEAKER_TTS_API_KEY` is set.
- Response must be uncompressed PCM **WAV** bytes (verified by `RIFF` header). If a server
  returns MP3 despite `response_format: "wav"`, bridge raises a clear error rather than
  feeding MP3 into ALSA.

Environment variables:
- `HERMES_SPEAKER_TTS_URL` *(required for `http`)* — full `/v1/audio/speech` URL.
- `HERMES_SPEAKER_VOICE` — voice ID to send (default for `http` is `af_heart`).
- `HERMES_SPEAKER_TTS_MODEL` — optional `model` field (unset by default).
- `HERMES_SPEAKER_TTS_API_KEY` — optional bearer token.
- `HERMES_SPEAKER_TTS_TIMEOUT` — seconds, default `60`.
- `HERMES_SPEAKER_TTS_SPEED` — optional speed factor sent to server.

> **systemd note:** inside `Environment=` lines in systemd units/drop-ins, `$HOME` is
> **not** shell-expanded. Use absolute paths (or systemd specifiers like `%h`), and if a
> value contains a literal `%` write it as `%%`. Replace `/path/to/...` in example drop-ins
> before use.

---

## 3. Alternative TTS models — proposals with verified licenses and languages

Licenses below were checked against official GitHub, Hugging Face and PyPI metadata.
Always distinguish **three separate license layers**: the TTS *engine code*, the voice/model
*weights files*, and any *phonemizer binary* run underneath (e.g. `espeak-ng` is GPL-3.0).
Licenses can differ between voices even within one voice collection (like Piper).

| Alternative | Engine code license | Model / voice weights license | Polish (`pl`) | English (`en`) | Compute | Bridge backend & recipe |
|---|---|---|---|---|---|---|
| **Chatterbox Multilingual (V3)** (`ResembleAI/chatterbox`, PyPI `chatterbox-tts`) | **MIT** | **MIT** (HF card `license: mit`) | **Yes** (`pl` verified in upstream `SUPPORTED_LANGS` — one of 23 languages) | Yes (`en`) | 0.5B model — **GPU (`cuda`) recommended**; `cpu` supported | `command` via bundled adapter [`../tools/tts_adapters/chatterbox_tts.py`](../tools/tts_adapters/chatterbox_tts.py) — see §4.C |
| **Piper** CLI + Polish voices `pl_PL-gosia-medium`, `pl_PL-darkman-medium`, `pl_PL-mc_speech` | Current PyPI `piper-tts` (1.9.2) and `OHF-Voice/piper1-gpl`: **GPL-3.0-or-later**; archived original `rhasspy/piper` releases were **MIT** | HF collection card `license: mit`; each voice `MODEL_CARD` states **CC0** dataset license for `gosia`, `darkman`, `mc_speech` (note: `gosia` card notes fine-tuning from `hifi_tts_92` base — review base terms such as Hi-Fi TTS CC BY attribution if distributing) | **Yes** (`pl_PL`) | Yes (`en_*` voices) | **CPU, very fast** — **E2E tested here:** `pl_PL-gosia-medium` via our `CommandTtsBackend` produced 4.9 s of Polish speech in **0.74 s wall time on CPU**, auto-converted to 48 kHz stereo S16 | `command` CLI — exact tested command in §4.B |
| **Kokoro-82M** (`hexgrad/Kokoro-82M`) via **Kokoro-FastAPI** (`remsky/Kokoro-FastAPI`) | Kokoro-FastAPI GitHub **Apache-2.0** | **Apache-2.0** weights (stated in model README: "Apache-licensed weights") | **Not in standard Kokoro-FastAPI** (README has no Polish support listed; verified via README check — don't assume `pl` works out of the box; Kokoro-FastAPI also supports `espeak`-based voices for listed languages only) | **Yes** (English verified, e.g. voice `af_heart`) | **CPU** Docker image (`kokoro-fastapi-cpu`) or GPU image — persistent server (model stays warm) | **`http` backend** to `http://127.0.0.1:8880/v1/audio/speech` — see §4.D. Alternative pure-ONNX runner: `thewh1teagle/kokoro-onnx` (**MIT** code, Apache-2.0 weights) |
| **eSpeak NG** (`espeak-ng`) | GPL-3.0 | Formant/rule-based voices bundled with engine | Yes (`-v pl`) | Yes (`-v en-us` / `en`) | CPU, **milliseconds** (formant synth) | `command` CLI — command contract verified on Debian `trixie` (`RIFF`, 16-bit mono, 22050 Hz WAV) — §4.E |

**Notes on the table above:**
- **Best permissive Polish weights:** Chatterbox Multilingual (`pl`, MIT code + MIT weights),
  accepting its 0.5B model size, GPU preference and upstream's archived/unmaintained status
  (see below). Adapter script is unit-tested; full Chatterbox model inference was **not**
  executed in our build environment — budget time to download weights and benchmark on
  your GPU/CPU.
- **Fastest practical Polish alternative with permissive voice dataset terms:** Piper with
  a Polish voice — very fast on CPU and natural-sounding. Engine licence note: modern
  `piper-tts` / `piper1-gpl` is **GPL-3.0-or-later** while original archived `rhasspy/piper`
  was **MIT**. Our bridge invokes Piper as a **separate CLI process** (no GPL code linked
  into our MIT bridge), and individual Polish `MODEL_CARD`s specify **CC0** datasets (check
  base-model notes on `gosia`). If redistributing an appliance with a GPL-3.0 Piper binary,
  comply with GPL-3.0 for that binary. Piper voices (`~60 MB` `.onnx` + small `.onnx.json`)
  are downloaded by you from HF and must never be committed into this repo.
- **Kokoro note on G2P:** the standard `kokoro` Python pipeline (`misaki`) uses `espeak-ng`
  (GPL-3.0 binary) for phonemization of several languages; running a GPL binary as a
  subprocess does not turn your Python code GPL, but packaging/distributing `espeak-ng`
  binaries has GPL obligations.
- **Non-commercial options (explicitly NOT for commercial use):**
  - **F5-TTS** (`SWivid/F5-TTS`): model weights are **CC BY-NC 4.0** (non-commercial).
  - **Silero TTS** (`snakers4/silero-models`): license file is **CC BY-NC-SA 4.0** (non-commercial, share-alike).
  - **Coqui XTTS v2** (`coqui/XTTS-v2`): HF `license: other` = Coqui Public Model License (non-commercial).
- **Cloud TTS / other OpenAI-compatible TTS services:** our `http` backend works with any
  server implementing `POST /v1/audio/speech` returning WAV (`response_format: "wav"`) and
  optional Bearer auth — point `HERMES_SPEAKER_TTS_URL` and `HERMES_SPEAKER_TTS_API_KEY` at
  your own server. Check provider terms (and network privacy) for hosted services. Tools
  that output only MP3 (like default `edge-tts` CLI) would need a WAV-conversion wrapper
  (e.g. `ffmpeg`) or a local HTTP adapter before our `command`/`http` WAV reader.

---

## 4. Step-by-step recipes

### A. Wilga (recommended default — nothing extra to do)

Default when `HERMES_SPEAKER_TTS_BACKEND` is unset (or set to `wilga`):

```bash
pip install -r server/requirements.txt   # includes wilga
# Optional override via env or systemd drop-in:
export HERMES_SPEAKER_TTS_BACKEND=wilga
export HERMES_SPEAKER_TTS_LANG=pl
export HERMES_SPEAKER_VOICE=tomasz      # or marta, dorota, kuba, jerzy, zosia, nela; en: emma, henry, james
```

When switching TTS away from Wilga, you may install only the non-Wilga requirements in a
fresh venv (`numpy`, `faster-whisper`, `pyopen-wakeword`, `onnxruntime`) — `wilga` won't be imported.

### B. Piper Polish voice (`pl_PL-gosia-medium`) via `command` — **E2E tested here**

1. Install Piper into its **own** venv and download the voice `.onnx` + `.onnx.json` pair into
   a private models dir (keep both files in the **same** directory with matching base names):

```bash
mkdir -p ~/.local/share/hermes-tts/models
python3 -m venv ~/.local/share/hermes-tts/piper-venv
~/.local/share/hermes-tts/piper-venv/bin/pip install piper-tts

BASE=https://huggingface.co/rhasspy/piper-voices/resolve/main/pl/pl_PL/gosia/medium
curl -fL "$BASE/pl_PL-gosia-medium.onnx"      -o ~/.local/share/hermes-tts/models/pl_PL-gosia-medium.onnx
curl -fL "$BASE/pl_PL-gosia-medium.onnx.json" -o ~/.local/share/hermes-tts/models/pl_PL-gosia-medium.onnx.json
```

2. Configure the bridge (use absolute paths — do not rely on `$HOME` inside systemd `Environment=`):

```bash
export HERMES_SPEAKER_TTS_BACKEND=command
export HERMES_SPEAKER_TTS_COMMAND="/ABS/HOME/.local/share/hermes-tts/piper-venv/bin/python -m piper -m /ABS/HOME/.local/share/hermes-tts/models/pl_PL-gosia-medium.onnx --output_file {out_wav}"
# Text is piped automatically on stdin because neither {text} nor {text_file} is present.
export HERMES_SPEAKER_TTS_COMMAND_TIMEOUT=60
```

- Ready-made drop-in template: [`../server/systemd/dropins/92-tts-piper-command.conf.example`](../server/systemd/dropins/92-tts-piper-command.conf.example).
- **Verified result in our build check:** with `pl_PL-gosia-medium` on CPU, `synthesize("Dzień dobry! Temperatura w salonie wynosi dwadzieścia jeden stopni.")` produced 4.90 s of speech (peak ~99% full scale) in **0.74 s wall time**, returned as 48 kHz stereo S16 WAV.
- To try `darkman` or `mc_speech` instead, download their `.onnx` and `.onnx.json` pair into
  the same directory and change the `-m` path (`pl/pl_PL/darkman/medium/...` or
  `pl/pl_PL/mc_speech/medium/...`), checking each voice's `MODEL_CARD` licence notes.

### C. Chatterbox Multilingual Polish (MIT weights, `pl`) via `command` + adapter

Adapter included in repo: [`../tools/tts_adapters/chatterbox_tts.py`](../tools/tts_adapters/chatterbox_tts.py).
It uses the documented upstream API `ChatterboxMultilingualTTS.from_pretrained(device=..., t3_model="v3")`
and `model.generate(text, language_id="pl")`, and writes a 16-bit mono WAV at `model.sr`
(the bridge then converts to 48 kHz stereo). Heavy imports happen only at run time; the
adapter's WAV writing and CLI arguments are unit-tested with a fake model.

1. Install upstream `chatterbox-tts` in a **separate** venv (it pulls PyTorch — large install):

```bash
python3 -m venv ~/.local/share/hermes-tts/chatterbox-venv
~/.local/share/hermes-tts/chatterbox-venv/bin/pip install chatterbox-tts
```

2. Configure the bridge to call that venv's Python with the adapter:

```bash
export HERMES_SPEAKER_TTS_BACKEND=command
export HERMES_SPEAKER_TTS_COMMAND="/ABS/HOME/.local/share/hermes-tts/chatterbox-venv/bin/python /ABS/PATH/TO/hermes-l05g/tools/tts_adapters/chatterbox_tts.py {out_wav} --text-file {text_file} --language pl --device cuda --t3-model v3"
export HERMES_SPEAKER_TTS_COMMAND_TIMEOUT=120
```

Important caveats:
- **First run downloads model weights** from Hugging Face (`ResembleAI/chatterbox`).
- **GPU vs 4 GB bridge GPU:** `--device cuda` is recommended by upstream for 0.5B models.
  **Do NOT load extra models onto the same 4 GB GTX 1050 Ti while the ASR+KWS bridge is resident**
  (it caused CUDA OOM in our production incident — see `SERVER.md` §4). Use `--device cpu` to
  keep VRAM free (benchmark speed on your CPU — each CLI call loads the model into memory per
  utterance unless you wrap a persistent server!), or point `--device cuda` at a second GPU.
- **Process-per-call model load cost:** because `command` starts a fresh Python process per
  utterance, a heavy model like Chatterbox pays model loading on each call. If that makes
  replies too slow, run Chatterbox behind a tiny local OpenAI-compatible HTTP wrapper you
  keep running and use the **`http`** backend instead (contributions of a small persistent
  Chatterbox HTTP adapter are welcome).
- **Voice cloning:** `--voice-prompt /abs/path/reference.wav` passes `audio_prompt_path` to
  upstream `generate()` (omit it for Chatterbox's default voice). Only clone voices you have
  explicit permission/rights to synthesize. Upstream embeds its watermarking pipeline.
- **Upstream maintenance status:** Resemble AI marked Chatterbox as retired research in
  August 2026; code and weights remain publicly available under **MIT** with no support.

### D. Kokoro-82M via Kokoro-FastAPI (Apache-2.0) through `http` (English)

From upstream `remsky/Kokoro-FastAPI` README (Apache-2.0; container images published by upstream —
we did not pull/run this container here; commands are upstream-documented):

```bash
# Run on loopback only (127.0.0.1) so unauthenticated TTS is not exposed to your whole LAN:
docker run -d --name kokoro-fastapi --restart unless-stopped \
  -p 127.0.0.1:8880:8880 ghcr.io/remsky/kokoro-fastapi-cpu:latest
```

Bridge configuration (use absolute URL; `af_heart` is an upstream-documented Kokoro voice):

```bash
export HERMES_SPEAKER_TTS_BACKEND=http
export HERMES_SPEAKER_TTS_URL=http://127.0.0.1:8880/v1/audio/speech
export HERMES_SPEAKER_VOICE=af_heart
# Match the rest of the bridge for English if desired:
export HERMES_SPEAKER_WAKE_LANGUAGE=en
export HERMES_SPEAKER_KWS_BACKEND=pyopen_wakeword   # English "Hey Hermes" KWS on CPU
```

- Test the server independently before pointing the bridge at it (returns WAV audio):
  `curl -fsS http://127.0.0.1:8880/v1/audio/speech -H 'Content-Type: application/json' -d '{"model":"kokoro","voice":"af_heart","input":"Hello from Hermes","response_format":"wav"}' --output /tmp/test-tts.wav`
- Ready-made drop-in template: [`../server/systemd/dropins/92-tts-http-kokoro.conf.example`](../server/systemd/dropins/92-tts-http-kokoro.conf.example).
- **Language scope:** Kokoro-FastAPI's README (checked) does not list Polish support —
  use this recipe for **English** output. If you need permissive **Polish**, use
  Chatterbox Multilingual (MIT) or Piper Polish voices above.

### E. eSpeak NG instant fallback via `command` (robotic, zero neural model download)

Good for verifying the `command` TTS plumbing in seconds before downloading large models.
Command contract verified in a clean Debian `trixie` container: reading UTF-8 text on stdin
and writing `-w` output produced a `RIFF` PCM 16-bit mono 22050 Hz WAV file (which our
backend converts to 48 kHz stereo):

```bash
export HERMES_SPEAKER_TTS_BACKEND=command
export HERMES_SPEAKER_TTS_COMMAND="espeak-ng -v pl -s 150 -w {out_wav}"   # for English: espeak-ng -v en-us -w {out_wav}
```

`eSpeak NG` binary is GPL-3.0 (run as external subprocess).
