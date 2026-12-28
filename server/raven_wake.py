"""Template-based wake detection with Raven (optional legacy backend).

Requires `rhasspy-wake-raven` (installed separately) and a directory of the
user's own wake-word WAV templates recorded via speaker/record-wake-samples.sh.
Templates are personal voice recordings and are not shipped in this repository.
"""

from pathlib import Path
import threading
import time


class RavenWake:
    def __init__(self, template_dir, probability_threshold=0.5, debug=False, keyword_name="hermes"):
        self.debug = debug
        self.template_dir = Path(template_dir)
        self.probability_threshold = probability_threshold
        self.keyword_name = keyword_name
        from rhasspywake_raven import Raven

        self._raven_cls = Raven
        self.templates = [
            Raven.wav_to_template(path, name=path.name)
            for path in sorted(self.template_dir.glob("*.wav"))
        ]
        if not self.templates:
            raise ValueError(f"No Raven templates (*.wav) in {self.template_dir}")
        self.lock = threading.Lock()
        self.raven = self._new_engine()

    def _new_engine(self):
        return self._raven_cls(
            self.templates,
            keyword_name=self.keyword_name,
            probability_threshold=self.probability_threshold,
            minimum_matches=1,
        )

    def reset(self):
        with self.lock:
            self.raven = self._new_engine()

    def feed(self, pcm: bytes) -> list[str]:
        started = time.monotonic()
        with self.lock:
            matches = self.raven.process_chunk(pcm)
            names = [self.templates[index].name for index in matches]
        elapsed = time.monotonic() - started
        if self.debug and elapsed > 0.25:
            print(f"Raven processing slow: {elapsed:.3f}s for {len(pcm)} bytes", flush=True)
        return names
