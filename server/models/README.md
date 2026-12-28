# Bundled English "Hey Hermes" model (`hey_hermes.tflite`)

`hey_hermes.tflite` is **not trained by this project**. It is the ready-made English
"Hey Hermes" wake-word model distributed with
[Nous Research's `hermes-agent`](https://github.com/NousResearch/hermes-agent)
(`speech/wake_word/wakewords/hey_hermes.tflite`).

- **Upstream license:** MIT (`LICENSE-hermes-agent.txt` in this directory; Copyright
  (c) 2025 Nous Research).
- **Provenance (per upstream README):** trained with the
  [openWakeWord](https://github.com/dscripka/openWakeWord) training pipeline using
  synthetic TTS-generated speech; upstream README states redistribution is
  permitted under the openWakeWord license (Apache-2.0). We also include the MIT
  license of the repository it was distributed in.
- **Runtime:** [pyopen-wakeword](https://github.com/rhasspy/pyopen-wakeword)
  (Apache-2.0), which bundles the shared melspectrogram and embedding models
  inside its wheel — no extra downloads at startup, runs on CPU.
- **SHA-256:** `744fdd81fedc28ff1b9268baee20876cdf9bf1bc6f06bc2ed5c9cbebc1a44b1d`
  (206,764 bytes).
- **Bridge backend:** `HERMES_SPEAKER_KWS_BACKEND=pyopen_wakeword` (uses this file
  by default when `HERMES_SPEAKER_TFLITE_MODEL` is unset). Default threshold
  `0.6` (probability score in `0..1`, higher = stricter) and
  `confirmation_frames = 3`. Upstream defaults match sensitivity `0.6` and
  3 confirmation frames.

For **Polish "Hermes"**, use the project's own WhisperWinKws model published on
Hugging Face (link in the top-level `README.md`), which is a different model and
architecture (linear temporal probe on a Whisper large-v3-turbo encoder, MIT license).
