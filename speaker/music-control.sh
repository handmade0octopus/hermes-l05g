#!/bin/sh
# Token-protected local control for the music stream pipeline on HERMES_MUSIC_CTRL_PORT (8770).
# Invoked per connection by busybox nc -l -p "$HERMES_MUSIC_CTRL_PORT" -e "$BASE/music-control.sh".
#
# Volume arbitration is owned by the C++ daemon (hermes-control-armhf):
#  - Music volume lives in $BASE/music-volume (default 20) and is ONLY changed via
#    MUSIC ... commands (never VOLUME SET / volume-state!).
#  - Voice volume ($BASE/volume-state + $BASE/manual-volume or AUTO) is independent
#    and never overwritten by music commands.
#  - Music session active != music stream running: VOICE_STOP pauses the stream for
#    chime/TTS but keeps music session active in the daemon so VOICE END returns DAC
#    to music-volume. STOP (user stop) clears music session and any deferred marker.
#
# Deferred START contract:
#  - Marker $TMP_DIR/hermes-music-deferred is written atomically ONLY when daemon
#    reports voice=1 on START; NEVER cleared by VOICE_STOP.
#  - Cleared on user STOP and before each new START (re-created only if new START also
#    lands in voice=1).
#  - Resumed locally once daemon STATUS confirms voice=0 AND music_active=1 via
#    music-deferred-check.sh (from music-voice.sh resume, singleton background watcher
#    and music-loop.sh supervisor) through DEFER_START under an atomic mkdir lock so
#    concurrent resumes never start two music-stream-run.sh / aplay instances.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
if [ -r "$BASE/hermes-env.sh" ]; then
  # shellcheck source=hermes-env.sh
  . "$BASE/hermes-env.sh"
fi
export HERMES_BASE_DIR="$BASE"
TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
BUSYBOX="${HERMES_BUSYBOX:-/sbin/busybox}"
SERVER_IP="$HERMES_SERVER_IP"
PLAYBACK_DEV="${HERMES_ALSA_PLAYBACK_DEVICE:-hw:0,2}"
MUSIC_STREAM_PORT="${HERMES_MUSIC_STREAM_PORT:-8794}"

if [ ! -r "$HERMES_TOKEN_FILE" ]; then
  echo "Token file not readable" >&2
  exit 1
fi
TOKEN=$(cat "$HERMES_TOKEN_FILE" 2>/dev/null || true)
read -r AUTH COMMAND ARG
if [ -z "$TOKEN" ] || [ "$AUTH" != "$TOKEN" ] || [ -z "$COMMAND" ]; then
  exit 1
fi

CLIENT="$BASE/hermes-control-armhf"
PGID_FILE="$TMP_DIR/hermes-music.pgid"
DEFER_FILE="$TMP_DIR/hermes-music-deferred"
LOCK_DIR="$TMP_DIR/hermes-music-start.lock"
WATCH_LOCK="$TMP_DIR/hermes-music-deferred-watch.lock"
HAVE_START_LOCK=0
RAW_APLAY_MATCH="aplay -q -D $PLAYBACK_DEV -t raw -f S16_LE -r 48000 -c 2"
NC_STREAM_MATCH=""
if [ -n "$SERVER_IP" ]; then
  NC_STREAM_MATCH="nc $SERVER_IP $MUSIC_STREAM_PORT"
fi

field_from() {
  # field_from <status-text> <key> (pure shell, no forks)
  case " $1 " in
    *" $2="*) F_REST=${1#* $2=}; printf '%s' "${F_REST%% *}" ;;
  esac
}

trim_spaces() {
  T_OUT=${1#"${1%%[! ]*}"}
  T_OUT=${T_OUT%"${T_OUT##*[! ]}"}
  printf '%s' "$T_OUT"
}

mv_atomic() {
  # On L05G /bin/mv is toolbox (misparses -f); busybox mv handles -f via rename().
  if [ -x "$BUSYBOX" ]; then
    "$BUSYBOX" mv -f "$1" "$2" 2>/dev/null && return 0
  fi
  mv -f "$1" "$2"
}

valid_level() {
  case "${1:-}" in
    ''|*[!0-9]*) return 1 ;;
  esac
  [ "$1" -ge 0 ] 2>/dev/null && [ "$1" -le 100 ] 2>/dev/null
}

acquire_start_lock() {
  tries=0
  HAVE_START_LOCK=0
  while ! mkdir "$LOCK_DIR" 2>/dev/null; do
    if [ -f "$LOCK_DIR/owner" ]; then
      opid=$(cat "$LOCK_DIR/owner" 2>/dev/null || true)
      case "$opid" in ''|*[!0-9]*) opid="" ;; esac
      if [ -n "$opid" ] && ! kill -0 "$opid" 2>/dev/null; then
        rm -f "$LOCK_DIR/owner" 2>/dev/null || true
        if rmdir "$LOCK_DIR" 2>/dev/null; then
          continue
        fi
      fi
    fi
    tries=$((tries + 1))
    if [ "$tries" -ge 20 ]; then
      # Bounded wait (~0.6 s worst case); caller still checks music_stream_running.
      return 1
    fi
    sleep 0.03 2>/dev/null || sleep 1
  done
  echo "$$" > "$LOCK_DIR/owner" 2>/dev/null || true
  HAVE_START_LOCK=1
  return 0
}

release_start_lock() {
  if [ "${HAVE_START_LOCK:-0}" = "1" ]; then
    HAVE_START_LOCK=0
    opid=$(cat "$LOCK_DIR/owner" 2>/dev/null || true)
    if [ "$opid" = "$$" ]; then
      rm -f "$LOCK_DIR/owner" 2>/dev/null || true
      rmdir "$LOCK_DIR" 2>/dev/null || true
    fi
  fi
}

# Match music stream processes via ONE `busybox ps -o pid,args` snapshot (no per-PID
# tr/cat forks, no NUL-cmdline grep pitfalls). Never matches: music-control.sh,
# music-voice.sh, music-deferred-check.sh, control-loop.sh (port 8767), mic arecord,
# auto-volume-local, or aplay of *.wav chimes/TTS (those lack -t raw ...).
stop_music() {
  if [ -f "$PGID_FILE" ]; then
    PGID=$(cat "$PGID_FILE" 2>/dev/null || true)
    case "$PGID" in
      ''|*[!0-9]*) ;;
      *)
        if [ "$PGID" -gt 1 ] && [ "$PGID" != "$$" ] && [ "$PGID" != "$PPID" ]; then
          kill -9 -"$PGID" 2>/dev/null || true
        fi
        ;;
    esac
    rm -f "$PGID_FILE"
  fi
  "$BUSYBOX" ps -o pid,args 2>/dev/null | while IFS= read -r L_LINE; do
    case "$L_LINE" in
      *music-control.sh*|*music-voice.sh*|*music-deferred-check.sh*|*music-loop.sh*) continue ;;
      *control-loop.sh*|*stream-mic.sh*|*auto-volume-local*|*arecord*|*"ps -o "*) continue ;;
    esac
    L_MATCH=0
    case "$L_LINE" in
      *music-stream-run.sh*) L_MATCH=1 ;;
      *"$RAW_APLAY_MATCH"*) L_MATCH=1 ;;
    esac
    if [ "$L_MATCH" -eq 0 ] && [ -n "$NC_STREAM_MATCH" ]; then
      case "$L_LINE" in
        *"$NC_STREAM_MATCH"*) L_MATCH=1 ;;
      esac
    fi
    if [ "$L_MATCH" -eq 1 ]; then
      L_REST=${L_LINE#"${L_LINE%%[! ]*}"}
      L_PID=${L_REST%% *}
      case "$L_PID" in ''|*[!0-9]*) continue ;; esac
      if [ "$L_PID" != "$$" ] && [ "$L_PID" != "$PPID" ]; then
        kill -9 "$L_PID" 2>/dev/null || true
      fi
    fi
  done
}

music_aplay_alive() {
  FOUND=$(
    "$BUSYBOX" ps -o pid,args 2>/dev/null | while IFS= read -r L_LINE; do
      case "$L_LINE" in
        *music-control.sh*|*music-voice.sh*|*music-deferred-check.sh*|*"ps -o "*) continue ;;
      esac
      case "$L_LINE" in
        *"$RAW_APLAY_MATCH"*) echo 1; break ;;
      esac
    done
  )
  [ "$FOUND" = "1" ]
}

music_stream_running() {
  if music_aplay_alive; then
    return 0
  fi
  # Also count a just-spawned session whose PGID is already live before aplay execs.
  if [ -f "$PGID_FILE" ]; then
    pg=$(cat "$PGID_FILE" 2>/dev/null || true)
    case "$pg" in
      ''|*[!0-9]*) rm -f "$PGID_FILE"; return 1 ;;
    esac
    if [ "$pg" -gt 1 ] && kill -0 -"$pg" 2>/dev/null; then
      return 0
    fi
    rm -f "$PGID_FILE"
  fi
  return 1
}

spawn_stream_locked() {
  # Caller must hold start lock. Spawns one session and records its PGID atomically.
  setsid sh "$BASE/music-stream-run.sh" </dev/null >"$TMP_DIR/hermes-music.log" 2>&1 &
  SPID=$!
  printf '%s\n' "$SPID" > "$PGID_FILE.tmp.$$"
  mv_atomic "$PGID_FILE.tmp.$$" "$PGID_FILE"
}

spawn_deferred_watcher() {
  # Singleton lightweight background watcher (mkdir lock with dead-owner reclaim).
  # Exits as soon as deferred marker is gone (after start or user STOP), self-caps at
  # ~10 minutes. All FDs detached so nc -l never blocks.
  have_wlock=0
  if mkdir "$WATCH_LOCK" 2>/dev/null; then
    have_wlock=1
  else
    wopid=""
    if [ -f "$WATCH_LOCK/owner" ]; then
      wopid=$(cat "$WATCH_LOCK/owner" 2>/dev/null || true)
    fi
    case "$wopid" in
      ''|*[!0-9]*) have_wlock=0 ;;
      *)
        if ! kill -0 "$wopid" 2>/dev/null; then
          rm -f "$WATCH_LOCK/owner" 2>/dev/null || true
          if rmdir "$WATCH_LOCK" 2>/dev/null && mkdir "$WATCH_LOCK" 2>/dev/null; then
            have_wlock=1
          fi
        fi
        ;;
    esac
  fi
  if [ "$have_wlock" = "1" ]; then
    (
      # Busybox ash on L05G: EXIT trap (0) + explicit exit 0 only.
      trap 'rm -f "$WATCH_LOCK/owner" 2>/dev/null; rmdir "$WATCH_LOCK" 2>/dev/null || true' 0
      echo "$$" > "$WATCH_LOCK/owner" 2>/dev/null || true
      i=0
      while [ "$i" -lt 600 ]; do
        if [ ! -f "$DEFER_FILE" ]; then
          break
        fi
        if [ -f "$BASE/music-deferred-check.sh" ]; then
          sh "$BASE/music-deferred-check.sh" >/dev/null 2>&1 || true
        fi
        if [ ! -f "$DEFER_FILE" ]; then
          break
        fi
        i=$((i + 1))
        sleep 1
      done
      rm -f "$WATCH_LOCK/owner" 2>/dev/null || true
      rmdir "$WATCH_LOCK" 2>/dev/null || true
      exit 0
    ) </dev/null >/dev/null 2>&1 &
  fi
}

case "$COMMAND" in
  START)
    # Serialize START critical section against concurrent HTTP START / voice resume /
    # local deferred watcher. Never exec() while holding lock (EXIT trap would not run).
    acquire_start_lock || true
    trap 'release_start_lock' 0
    rm -f "$DEFER_FILE"
    # Optional ARG: explicit music volume 0..100 for this session. Without ARG, keeps
    # the remembered music-volume file (default safe 20).
    if [ -n "$ARG" ] && ! valid_level "$ARG"; then
      release_start_lock
      echo "err bad volume"
      exit 1
    fi
    if [ -n "$ARG" ]; then
      RESP=$("$CLIENT" MUSIC START "$ARG" 2>/dev/null || true)
    else
      RESP=$("$CLIENT" MUSIC START 2>/dev/null || true)
    fi
    MVOL=$(field_from "$RESP" music_volume)
    if [ -z "$MVOL" ]; then MVOL=20; fi
    VFLAG=$(field_from "$RESP" voice)
    # Never start raw PCM stream onto playback DAC while chime/TTS owns the speaker.
    if [ "$VFLAG" = "1" ]; then
      stop_music
      printf 'deferred %s %s\n' "$(date +%s)" "$$" > "$DEFER_FILE.tmp.$$"
      mv_atomic "$DEFER_FILE.tmp.$$" "$DEFER_FILE"
      release_start_lock
      echo "ok deferred voice=1 volume=$MVOL"
      spawn_deferred_watcher
      exit 0
    fi
    # Non-deferred START: marker stays removed. Idempotent if already running/starting.
    if music_stream_running; then
      release_start_lock
      echo "ok already running volume=$MVOL"
      exit 0
    fi
    if [ -z "$SERVER_IP" ]; then
      echo "HERMES_SERVER_IP is not set; cannot start music stream" >&2
      release_start_lock
      exit 1
    fi
    stop_music
    spawn_stream_locked
    release_start_lock
    echo "ok started pid=$SPID volume=$MVOL"
    exit 0
    ;;
  DEFER_START)
    # Internal command used ONLY by music-deferred-check.sh via tokenized stdin pipe.
    # Re-validates marker AND daemon voice=0 / music_active=1 INSIDE the atomic lock,
    # so a user STOP can never be overtaken by an in-flight deferred resume.
    acquire_start_lock || true
    trap 'release_start_lock' 0
    if [ ! -f "$DEFER_FILE" ]; then
      release_start_lock
      echo "ok deferred cleared"
      exit 0
    fi
    ST=$("$CLIENT" STATUS 2>/dev/null || true)
    VNOW=$(field_from "$ST" voice)
    MANOW=$(field_from "$ST" music_active)
    if [ "$MANOW" = "0" ]; then
      rm -f "$DEFER_FILE"
      release_start_lock
      echo "ok deferred cleared"
      exit 0
    fi
    if [ "$VNOW" != "0" ] || [ "$MANOW" != "1" ]; then
      # Still voice=1 (or unconfirmed): keep marker, never start aplay during voice.
      release_start_lock
      echo "ok deferred still-waiting voice=${VNOW:-unknown}"
      exit 0
    fi
    if music_stream_running; then
      rm -f "$DEFER_FILE"
      release_start_lock
      echo "ok already running"
      exit 0
    fi
    if [ -z "$SERVER_IP" ]; then
      echo "HERMES_SERVER_IP is not set; cannot start deferred music stream" >&2
      release_start_lock
      exit 1
    fi
    stop_music
    spawn_stream_locked
    rm -f "$DEFER_FILE"
    release_start_lock
    echo "ok deferred started pid=$SPID"
    exit 0
    ;;
  VOICE_STOP)
    # Voice-pause stop: kill music stream immediately so chime/TTS gets the DAC,
    # but KEEP music session active in daemon AND keep any deferred start marker.
    acquire_start_lock || true
    trap 'release_start_lock' 0
    stop_music
    release_start_lock
    echo "ok voice-stopped"
    exit 0
    ;;
  STOP)
    acquire_start_lock || true
    trap 'release_start_lock' 0
    rm -f "$DEFER_FILE"
    stop_music
    "$CLIENT" MUSIC STOP >/dev/null 2>&1 || true
    release_start_lock
    echo "ok stopped"
    exit 0
    ;;
  MVOL)
    # Music volume commands proxied straight to the arbitrating daemon (no lock held).
    SUB=${ARG%% *}
    SUB=$(trim_spaces "$SUB")
    VAL=""
    case "$ARG" in *" "*) VAL=$(trim_spaces "${ARG#* }") ;; esac
    case "$SUB" in
      SET)
        if ! valid_level "$VAL"; then
          echo "ERR music volume value"
          exit 2
        fi
        exec "$CLIENT" MUSIC SET "$VAL"
        ;;
      UP) exec "$CLIENT" MUSIC UP ;;
      DOWN) exec "$CLIENT" MUSIC DOWN ;;
      GET|STATUS|"") exec "$CLIENT" MUSIC STATUS ;;
      *) echo "ERR music syntax"; exit 2 ;;
    esac
    ;;
  VVOL)
    # Voice volume commands (manual-volume/volume-state/AUTO) proxied to the daemon.
    SUB=${ARG%% *}
    SUB=$(trim_spaces "$SUB")
    VAL=""
    case "$ARG" in *" "*) VAL=$(trim_spaces "${ARG#* }") ;; esac
    case "$SUB" in
      SET)
        if [ "$VAL" = "AUTO" ]; then
          exec "$CLIENT" VOLUME SET AUTO
        fi
        if ! valid_level "$VAL"; then
          echo "ERR volume value"
          exit 2
        fi
        exec "$CLIENT" VOLUME SET "$VAL"
        ;;
      AUTO) exec "$CLIENT" VOLUME SET AUTO ;;
      UP) exec "$CLIENT" VOLUME UP ;;
      DOWN) exec "$CLIENT" VOLUME DOWN ;;
      GET|STATUS|"") exec "$CLIENT" STATUS ;;
      *) echo "ERR volume syntax"; exit 2 ;;
    esac
    ;;
  VOLSTATUS)
    exec "$CLIENT" STATUS
    ;;
  STATUS)
    # Strictly read-only status: never mutates volume, session or marker files.
    ALIVE=0
    if music_aplay_alive; then
      ALIVE=1
    fi
    STATE=""
    OWNER=""
    PCM_STAT_FILE="/proc/asound/card${HERMES_ALSA_CARD:-0}/pcm2p/sub0/status"
    if [ -r "$PCM_STAT_FILE" ]; then
      while IFS= read -r L; do
        case "$L" in
          state:*) STATE=$(trim_spaces "${L#*:}") ;;
          owner_pid*) OWNER=$(trim_spaces "${L#*:}") ;;
        esac
      done < "$PCM_STAT_FILE"
    fi
    RESP=$("$CLIENT" STATUS 2>/dev/null || true)
    MVOL=$(field_from "$RESP" music_volume)
    SRC=$(field_from "$RESP" source)
    VACT=$(field_from "$RESP" voice)
    DEFERRED=0
    if [ -f "$DEFER_FILE" ]; then DEFERRED=1; fi
    echo "aplay_alive=$ALIVE pcm_state=${STATE:-none} pcm_owner=${OWNER:-none} music_volume=${MVOL:-20} source=${SRC:-unknown} voice=${VACT:-0} deferred=$DEFERRED"
    exit 0
    ;;
  *)
    echo "err unknown"
    exit 1
    ;;
esac
