# Licensing and third-party notices

**Code and model weights are MIT. One third-party runtime dependency — Wilga TTS — is non-commercial (CC BY-NC 4.0).** Read this section if you plan commercial use.

| Component | License | Origin / location |
|---|---|---|
| Bridge code, speaker C/C++ code, shell/Python scripts, training code, documentation in this GitHub repo (except bundled third-party model and files under `LICENSES/`) | **MIT** (`LICENSE`) | This project |
| Polish wake-word model weights (`hermes_win_linear_dyn.onnx`, `weights_folded.npz`) | **MIT** (`hf/hermes-wake-pl/LICENSE`, also `LICENSE`) | This project's own model, published on Hugging Face and mirrored in `hf/hermes-wake-pl/` |
| Wilga TTS Python package and voice models (`wilga` on PyPI, `lion-ai/wilga` on HF) — **recommended default** speech synthesis engine for spoken replies (switchable via `command`/`http` — see `docs/TTS.md`) | **CC BY-NC 4.0 (non-commercial)** | Third-party dependency (`lion-ai/wilga`), installed via `pip` — **not bundled in this repo** |
| English `hey_hermes.tflite` bundled model ("Hey Hermes" EN) | **MIT** (distribution repo) + **Apache-2.0** (openWakeWord training pipeline provenance) | `NousResearch/hermes-agent` — **not** trained by us (`server/models/`) |

## 1. Project code and Polish model weights — MIT

All software written for this project is released under the MIT license (`LICENSE`).
The project's Polish wake-word model weights (`hermes_win_linear_dyn.onnx` and
`weights_folded.npz`, on Hugging Face as `hermes-wake-pl` and mirrored in
`hf/hermes-wake-pl/`) are also released under the **MIT license** (full MIT text in
`hf/hermes-wake-pl/LICENSE` and root `LICENSE`).

The model's linear head was trained by the project author. Architecture,
hyperparameters, thresholds and evaluation results are documented in the model card
(`hf/hermes-wake-pl/README.md`) and `kws/README.md`.

As stated on the model card, the linear head was trained on a combination of real
and synthetic speech. The synthetic training clips were generated with Wilga TTS
(`lion-ai/wilga`, **CC BY-NC 4.0**) in a non-commercial research workflow; their
embeddings were computed with the MIT-licensed Whisper encoder. **No Wilga model
weights, no Wilga code and no generated audio clips are redistributed** in either
repository — only our trained linear head weights, metrics and 1-D numeric score
arrays. Wilga's CC BY-NC 4.0 license applies to Wilga itself and to its runtime
use for speech synthesis, not to this repository's MIT-licensed code. Anyone
deploying commercially who prefers training data generated exclusively with
commercially licensed TTS can synthesize equivalent clips with their chosen
permissively licensed TTS and retrain the linear probe using the scripts in `kws/`.

## 2. Recommended default TTS runtime (spoken replies) — Wilga, CC BY-NC 4.0 (non-commercial)

Wilga is our **recommended default** for spoken replies, **not a required component**.
This section concerns a **third-party runtime dependency for text-to-speech synthesis**,
separate from the wake-word model and its MIT license.

- Package: `wilga` on PyPI (`license_expression` = `CC-BY-NC-4.0`) and models at
  <https://huggingface.co/lion-ai/wilga> — **CC BY-NC 4.0 International**.
  It is installed by `pip` on your machine; Wilga's code and model weights are
  **not** redistributed inside this GitHub repository or the wake-word model repo.
  Only license/attribution reference texts are kept in `LICENSES/` (see below).
- Because the bridge's recommended default is Wilga for synthesizing spoken answers,
  **running the bridge with that default Wilga TTS is for non-commercial use only**.
- **Swapping TTS is built in:** `HERMES_SPEAKER_TTS_BACKEND` selects `wilga` (default),
  `command` (any external TTS CLI producing WAV, no shell) or `http` (any OpenAI-compatible
  `/v1/audio/speech` server returning WAV). When `command` or `http` is selected,
  `wilga` is not imported at all and can be omitted from installation. Step-by-step
  recipes and license-verified alternatives (MIT Chatterbox Multilingual with Polish,
  Piper with CC0-dataset Polish voices, Apache-2.0 Kokoro-FastAPI, eSpeak NG) are in
  [`docs/TTS.md`](docs/TTS.md).
- License text of CC BY-NC 4.0 for reference: `LICENSES/CC-BY-NC-4.0.txt`.
  Wilga's attribution `NOTICE` (referencing tiny-voca Apache-2.0 by Muhammed Nazeem,
  CMUdict BSD-2 by Carnegie Mellon University, and PoliMorf 2-clause BSD by its
  authors) is included verbatim for reference in `LICENSES/WILGA-NOTICE.txt` and
  upstream at <https://huggingface.co/lion-ai/wilga/blob/main/NOTICE>.

## 3. Bundled English "Hey Hermes" model — attribution

`server/models/hey_hermes.tflite` is **Nous Research's** pre-trained English
"Hey Hermes" model taken from `NousResearch/hermes-agent`
(<https://github.com/NousResearch/hermes-agent>, path
`speech/wake_word/wakewords/hey_hermes.tflite`). It was **not** trained by us.

- Distributed in `NousResearch/hermes-agent` under the **MIT License**
  (Copyright (c) 2025 Nous Research — full license text included at
  `server/models/LICENSE-hermes-agent.txt`).
- Upstream model README states it was trained with the openWakeWord training
  pipeline (`dscripka/openWakeWord`, **Apache-2.0**) on synthetic TTS speech and
  that redistribution is permitted under the openWakeWord license (Apache-2.0).
- Model SHA-256: `744fdd81fedc28ff1b9268baee20876cdf9bf1bc6f06bc2ed5c9cbebc1a44b1d`.
- Attribution for the upstream project: `hermes-agent` © 2025 Nous Research (MIT).

## 4. Encoder and inference libraries (not redistributed in git, installed via pip)

- **Whisper `large-v3-turbo`** by OpenAI — **MIT**.
  - `mobiuslabsgmbh/faster-whisper-large-v3-turbo` on Hugging Face — **MIT**
    (CTranslate2 conversion of Whisper `large-v3-turbo`). We do not redistribute
    encoder weights in this repo; `faster-whisper` downloads them from HF on first run.
- **`faster-whisper`** (`SYSTRAN/faster-whisper`) — **MIT**.
- **CTranslate2** (`OpenNMT/CTranslate2`) — **MIT**.
- **`onnxruntime`** (`microsoft/onnxruntime`) — **MIT**.
- **`pyopen-wakeword`** (`rhasspy/pyopen-wakeword`) — **Apache-2.0** (fork of openWakeWord).
- **`openWakeWord`** (`dscripka/openWakeWord`) — **Apache-2.0**.
- **`rhasspy-wake-raven`** (optional legacy template backend, not installed by default)
  — **MIT** (Raven by Rhasspy).
- **`numpy`** — **BSD-3-Clause** (with bundled components under 0BSD, MIT, Zlib and CC0-1.0
  per its PyPI `license_expression`).
- **`pywebrtc-audio`** (optional mic preprocessing, off by default,
  `github.com/strands-labs/pywebrtc-audio`) — **Apache-2.0**.
- **`py-webrtcvad` / `webrtcvad` / `webrtcvad-wheels`** (`wiseman/py-webrtcvad`,
  optional WebRTC VAD tail guard `SpeechTailTracker` for `whisper_last_word`
  endpointing; when not installed an RMS-only fallback is used) — **MIT** wrapper
  (VAD algorithm itself derives from Google's BSD-3-Clause WebRTC — reference
  license texts for both are in `LICENSES/WEBRTC-VAD-ATTRIBUTION.txt`).

### Optional music streaming external tools (NOT bundled, NOT required for voice)

The optional music/volume HTTP service (`server/music_server.py`) can stream local
internet radio URLs directly and can optionally invoke two external command-line
programs that **you** install on your server. They are executed as separate child
processes via argument-list `subprocess.run` (never `shell=True`); **neither their
code nor their binaries are included in this repository** and **voice wake/ASR/TTS
works completely without them**:

- **`yt-dlp`** (`yt-dlp/yt-dlp`, <https://github.com/yt-dlp/yt-dlp>) — **Unlicense**
  (public domain dedication). Used only if you request YouTube or URL-based
  resolution via `music.py play`; pure `radio` presets do not require `yt-dlp`.
  You are responsible for complying with the terms of service of any streaming
  platform you access with `yt-dlp` and for copyright rules in your country.
- **`ffmpeg`** (decoded PCM output only, <https://ffmpeg.org/>) — **LGPL-2.1-or-later
  or GPL-3.0-or-later depending on how your build is configured**. Check your own
  binary with `ffmpeg -L` (Ubuntu/Debian default builds are typically LGPL with
  some optional GPL components enabled — `ffmpeg -L` reports the effective license).
  Because `music_server.py` communicates with `ffmpeg` only by spawning a separate
  process and reading/writing pipes (arm's-length IPC, no linking), `ffmpeg` licensing
  does **not** change the MIT license of this project's source code.
- Internet radio station names and stream URLs in `RADIO_PRESETS` (e.g. Radio ZET,
  Radio 357, RMF FM, Radio Jedynka, Trójka, Czwórka, Nowy Świat, Eska, Złote Przeboje,
  Meloradio, Wnet, Antyradio) identify third-party broadcasters and their public
  stream endpoints. No station audio is bundled or redistributed; streams are played
  on demand at the user's request and remain subject to each broadcaster's terms.

### Optional Wi-Fi software root tool (`unlock/wifi/`) — dependencies NOT bundled in git

The Wi-Fi software root unlock tool is original code written for this project and
licensed MIT like the rest of our source. It is **optional** and never needed by the
speaker runtime or voice bridge. Its runtime dependencies are installed by **you**
via `pip` / your OS package manager and **none of their code is vendored into git**:

- **`aioquic`** (`==1.1.0` pinned — required for `QuicProtocolVersion.DRAFT_29`
  support used by Chromium 86 `QuicTransport`) — **BSD-3-Clause**
  (`Copyright (c) Jeremy Lainé`, <https://github.com/aiortc/aioquic>). Verified stock
  PyPI 1.1.0 (hashes match upstream wheel RECORD). pip dependencies installed
  normally with it: `certifi` (**MPL-2.0** — unmodified Mozilla CA bundle package),
  `cryptography` (**Apache-2.0 OR BSD-3-Clause**), `pyOpenSSL` (**Apache-2.0**),
  `service-identity` (**MIT**), and by default `pylsqpack` (**BSD-3-Clause** wrapper
  `Copyright (c) 2019 Jeremy Lainé`, bundling native `ls-qpack` **MIT**
  `Copyright (c) 2018 LiteSpeed Technologies Inc`). Standard `pip install` of
  `aioquic==1.1.0` resolves `pylsqpack` `0.3.24` with prebuilt wheels — verified
  working on both Python 3.12 and Python 3.13 (plus an alternative
  `pip install --no-deps aioquic==1.1.0` + the four non-`pylsqpack` dependencies
  also works if an exotic platform lacks `pylsqpack` wheels, since our runner
  uses QUIC streams/datagrams rather than HTTP/3 QPACK).
- **`pychromecast`** (verified `14.1.1`) — **MIT**
  (`homeassistant-libs/pychromecast`). Stock PyPI package — includes upstream
  `pychromecast.controllers.dashcast.DashCastController`, which we use to launch the
  public third-party Cast receiver app **DashCast** (`appId 84912283`, by its author
  "MadMod") for its intended purpose (loading a URL on a Cast device). DashCast app
  code itself is **not** bundled or modified; `pychromecast` pip dependencies are
  installed by pip unmodified on the user's PC (`casttube` **MIT**, `zeroconf`
  **LGPL-2.1-or-later** — external unmodified library, `protobuf` **BSD-3-Clause**,
  `requests` **Apache-2.0** with `urllib3` **MIT**, `charset-normalizer` **MIT**,
  `idna` **BSD-3-Clause**, and `ifaddr` **MIT**).
- **`esprima`** (`==4.0.1`, `Kronuz/esprima-python`) — **BSD-2-Clause**
  (`Copyright JS Foundation and other contributors, https://js.foundation/`).
  Used for optional JavaScript syntax validation of generated payload scripts
  (`uaf_js.py` wraps `import esprima` in `try/except ImportError`, so it degrades
  gracefully if omitted). Exact SPDX verified from upstream `LICENSE.BSD`
  (**BSD-2-Clause** — two conditions, no non-endorsement clause).
- **External PC executables (installed by OS, run via `subprocess` list args, never bundled):**
  - OpenSSH client tools **`ssh`** and **`ssh-keygen`** (OpenSSH portable — BSD-style licenses)
    for generating fresh per-device ECDSA keys and verifying key-only root SSH.
  - Cross compiler **`arm-linux-gnueabihf-gcc`** (package `gcc-arm-linux-gnueabihf`,
    GCC **GPL-3.0 with Runtime Library Exception**) used as an external build tool to
    compile our own freestanding ARM C and assembly helper (`csrc/helper.c` and assembly
    startup, `-nostdlib`, pure `svc` syscalls — zero libc/libgcc linked). A compiler tool's
    GPL license does not change the license of code compiled from your own sources; our
    helper source and assembly are MIT. Prebuilt flat Thumb `.bin` payloads and JS kits
    in `l05g_root_lib/data/` (non-ELF raw code blobs / text) are compiled from the included
    `csrc/` sources and verified byte-for-byte by `rebuild_data.py --check`.
- **Deliberately NOT a dependency — `unicorn` emulator:** an optional offline precheck
  in our helper builder can use Python `unicorn` if you separately installed it for
  research; **it is skipped automatically when absent and is never in our
  `requirements.txt`**. Upstream Unicorn engine `COPYING` is **GPL-2.0** (despite some
  wheel metadata strings saying BSD), so we deliberately never install it by default
  or bundle it — keeping all default `pip` installs for this tool free of GPL libraries.

## 5. Evaluation / calibration datasets used for negative testing (NOT redistributed here)

Only aggregate metrics and 1-D numeric model score arrays are published — no raw
audio from any dataset is distributed in this repository or on the model page.

- **FLEURS** (`google/fleurs`) — **CC BY 4.0** (<https://huggingface.co/datasets/google/fleurs>).
  Used as negative speech material for threshold calibration (`fleurs_test_cont` from the
  FLEURS test split) and frozen negative evaluation (`fleurs_train` from the FLEURS train
  split). Credit: Conneau et al., "FLEURS: Few-shot Learning Evaluation of Universal
  Representations of Speech", licensed CC BY 4.0.
- **AudioSet** (HF mirror `agkphysics/AudioSet`, dataset card marked **CC BY 4.0**) —
  a small frozen slice (0.96 h) used for negative evaluation only. Underlying audio
  clips come from YouTube and remain subject to their respective owners'/YouTube
  terms; nothing from AudioSet is redistributed.

## 6. Community rooting / research references (credited, not vendored)

We do **not** include any code or scripts from these GPL projects in this MIT repo.
Our U-Boot ramfs procedure and tooling were written independently for L05G; they build
on general knowledge shared by the XiaoAi speaker rooting community:

- **`duhow/xiaoai-patch`** — GPL-3.0, <https://github.com/duhow/xiaoai-patch>.
- **`sh4tteredd/xiaoai-patch`** — GPL-3.0, <https://github.com/sh4tteredd/xiaoai-patch>
  (`research/l09g` notes — `L09G` has different offsets/partitions than `L05G`).
- **`cotofledo/l09g-cortana`** — MIT, <https://github.com/cotofledo/l09g-cortana>.

We also thank **Xiaomi** for the hardware and **Nous Research** for Hermes Agent and
the bundled `hey_hermes.tflite` model. Product names are trademarks of their respective
owners and are used only to identify compatible hardware. This is an independent
hobby/interoperability project, not affiliated with or endorsed by Xiaomi, Google
or Nous Research.

### Wi-Fi software root tool (`unlock/wifi/`) — CVE credits, adapted MIT pattern and DashCast role

`unlock/wifi/` is **our own original Wi-Fi root implementation, MIT-licensed**, and is
also used in this documentation and `docs/SECURITY.md` §6 to explain the real LAN
attack surface of stock Chromium 86 on build `1.52.272222`.

**Vulnerabilities used in the chain (credited, public identifiers):**

- **`CVE-2021-30599`** (Type Confusion in V8, TurboFan) — Chromium bug **`1234770`**
  (<https://crbug.com/1234770>), reported by **Manfred Paul** on 2021-07-30.
  - The renderer trigger skeleton pattern (`stage1` / `doArbRead`) in
    `unlock/wifi/l05g_root_lib/data/js_prelude.js` is **adapted from the reference PoC
    pattern** in **`anvbis/chrome_v8_ndays`** (<https://github.com/anvbis/chrome_v8_ndays>),
    distributed under the **MIT License** (`Copyright (c) 2022 Anvbis`).
  - **Full verbatim MIT license text and copyright notice for Anvbis** are included in
    **`unlock/wifi/ATTRIBUTION.txt`** (and reproduced below). That adapted trigger
    pattern only is under that MIT copyright; all other code in `unlock/wifi/` is
    original to this project and under root MIT `LICENSE` (which is compatible).
- **`CVE-2021-38002`** (Use after free in Web Transport / `QuicTransport` UAF) —
  Chromium bug **`1260940`** (<https://crbug.com/1260940>), reported by **`@__R0ng`
  of 360 Alpha Lab** on 2021-10-28. The `QuicTransport` UAF exploitation, `UL` OOB
  `ebCS_B` leak scoring, ROP layout, Mojo plumbing, C helpers (`csrc/`) and Python
  runner/stage scripts are **original code written for this project** (no public PoC
  repository for `CVE-2021-38002` was copied).

MIT license text for the adapted `js_prelude.js` trigger pattern (identical to
`unlock/wifi/ATTRIBUTION.txt`):

```text
MIT License

Copyright (c) 2022 Anvbis

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

**DashCast:** public third-party Google Cast receiver app (`appId 84912283`,
namespace `urn:x-cast:com.madmod.dashcast`, by its developer "MadMod"). Both our
`unlock/wifi/` tool (via upstream `pychromecast.controllers.dashcast.DashCastController`)
and our security analysis use DashCast **only for its intended function of loading a
URL** on a Cast device. DashCast itself is **not exploited** and **no DashCast code or
assets are bundled**.

**Background research reading only — NO code used in this repository** (abandoned
research vectors evaluated during development, credited for completeness):

- `GHSL-2021-124` / **`CVE-2021-30528`** (Use after free in WebAuthentication), Chromium
  bug **`1206329`**, reported by **Man Yue Mo of GitHub Security Lab**
  (<https://securitylab.github.com/advisories/GHSL-2021-124-chrome/>,
  <https://github.com/github/securitylab> — **MIT**). Reading only — **no code used**.
- **`CVE-2021-30633`** (IndexedDB UAF), Chromium bug **`1247766`**, reference PoC in
  <https://github.com/RICSecLab/exploit-poc-public> (`CVE-2021-30633` — **Apache-2.0**).
  Abandoned research vector — **no code used**.

No Xiaomi or Google proprietary binaries, scripts, host keys or partition images
are included in this repository or in the Hugging Face model package (the DHCP
helper script touched during escalation is restored on-device from the speaker's
own read-only `/system.ro` filesystem and a reference copy of `insert_modules.sh`
is kept only on the device's own `/data/ssh`).
