"""Shared configuration helpers for the Hermes L05G speaker bridge.

All paths and network settings come from environment variables. Defaults are
safe and generic: state files live in a per-user data directory and the bridge
token is generated automatically on first start with mode 0600.
"""

from __future__ import annotations

import os
from pathlib import Path
import secrets


PL_ASR_PROMPT = (
    "Hermes, domowy asystent. Światło, jasność w procentach, temperatura, "
    "minutnik, stoper, włącz światło, wyłącz światło."
)
EN_ASR_PROMPT = (
    "Hermes, home assistant. Lights, brightness percent, temperature, "
    "timer, lights on, lights off."
)


def state_dir() -> Path:
    """Directory for token, last transcript and cached WAV results."""
    custom = os.environ.get("HERMES_SPEAKER_STATE_DIR", "").strip()
    if custom:
        return Path(custom).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "hermes-l05g"


def token_path() -> Path:
    custom = os.environ.get("HERMES_SPEAKER_TOKEN_FILE", "").strip()
    return Path(custom).expanduser() if custom else state_dir() / "token"


def read_or_create_token(create: bool = True) -> str:
    """Return bridge bearer token from env, token file, or create a new one."""
    env_token = os.environ.get("HERMES_SPEAKER_TOKEN", "").strip()
    if env_token:
        return env_token
    path = token_path()
    try:
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    except FileNotFoundError:
        pass
    if not create:
        raise FileNotFoundError(
            f"Bridge token not found at {path}. Set HERMES_SPEAKER_TOKEN or "
            "HERMES_SPEAKER_TOKEN_FILE, or let the server create it on startup."
        )
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)
    return token


def default_asr_prompt(language: str) -> str:
    return EN_ASR_PROMPT if language.lower().startswith("en") else PL_ASR_PROMPT


def default_voice(language: str) -> str:
    # Wilga TTS voices: Polish voices include marta, dorota, tomasz, etc.;
    # English voices include emma, henry, james (see lion-ai/wilga on Hugging Face).
    return "emma" if language.lower().startswith("en") else "marta"


def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()


def hermes_cli_path() -> Path:
    custom = os.environ.get("HERMES_SPEAKER_HERMES_BIN", "").strip()
    if custom:
        return Path(custom).expanduser()
    import shutil
    found = shutil.which("hermes")
    if found:
        return Path(found)
    return hermes_home() / "hermes-agent" / ".hermes" / "bin" / "hermes"


def default_agent_instruction(language: str, transcript: str, say_path: Path, bridge_url: str) -> str:
    """Instruction wrapper sent with each confirmed voice command to the LLM.

    Encourages short spoken answers and concrete spoken progress updates via
    say.py during long tool calls, without templated status spam.
    """
    say_cmd = f'{say_path}'
    if bridge_url != "http://127.0.0.1:8765" or os.environ.get("HERMES_SPEAKER_TOKEN_FILE"):
        # Only prefix environment overrides when non-default so the command stays short.
        env_parts = []
        if bridge_url != "http://127.0.0.1:8765":
            env_parts.append(f"HERMES_SPEAKER_BRIDGE_URL={bridge_url}")
        if os.environ.get("HERMES_SPEAKER_TOKEN_FILE"):
            env_parts.append(f"HERMES_SPEAKER_TOKEN_FILE={token_path()}")
        say_cmd = " ".join(env_parts) + " " + say_cmd
    if language.lower().startswith("en"):
        return (
            "This is a voice command from a Xiaomi speaker, confirmed by the wake word. "
            "Use your normal memory, SOUL and skills. Answer in English, naturally and "
            "briefly, in at most two sentences, with no Markdown or lists. If you can "
            "answer right away, do not send any status message. If you start a longer "
            "task or use tools, FIRST immediately run in the terminal "
            f"{say_cmd} with one short, natural message about this specific task and "
            "what you are doing. Do not use generic templates. During long work call "
            f"{say_path.name} only for genuinely new, concrete progress; do not repeat "
            "'still working'. Do not send the final answer via the status script, "
            "because the voice bridge plays the final answer separately. Command: "
            + transcript
        )
    return (
        "To jest potwierdzone słowem Hermes polecenie głosowe z głośnika Xiaomi. "
        "Używasz swojej zwykłej pamięci, SOUL i skilli. Odpowiedz po polsku, naturalnie "
        "i krótko, najwyżej dwoma zdaniami, bez Markdown i list. Jeśli możesz odpowiedzieć "
        "od razu, nie wysyłaj żadnego statusu. Jeśli zaczynasz dłuższą pracę albo używasz "
        "narzędzi, NAJPIERW natychmiast uruchom w terminalu "
        f"{say_cmd} z jednym krótkim, naturalnym komunikatem "
        "konkretnie o tym zadaniu i o tym, co właśnie robisz. Nie używaj szablonów ani "
        "ogólników. Podczas długiej pracy używaj skryptu statusowego tylko dla nowych, "
        "konkretnych informacji o postępie; nie powtarzaj 'nadal pracuję'. Nie wysyłaj "
        "przez niego końcowej odpowiedzi, ponieważ odtworzy ją osobno mostek głosowy. "
        "Polecenie: " + transcript
    )
