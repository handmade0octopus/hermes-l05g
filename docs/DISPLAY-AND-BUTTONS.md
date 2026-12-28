# Display, LEDs and buttons (Xiaomi L05G)

Complete reference for the front four-digit seven-segment display, the IS31FL3236 LED driver,
the stock clock IPC protocol, the top RGB indicator LED, and physical button input handling
on the Xiaomi Smart Speaker IR Control **L05G**.

Related documents:
- [SPEAKER.md](SPEAKER.md) — full speaker runtime, TCP/Unix protocols, volume and deployment.
- [ARCHITECTURE.md](ARCHITECTURE.md) — end-to-end system architecture.

---

## 1. Hardware overview

| Subsystem | Hardware / bus / device nodes | Notes |
|---|---|---|
| Four-digit 7-segment display | Driver IC `IS31FL3236A` (device tree compatible/name `is3236a@3c`, kernel driver `is31fl32xx`), I2C bus **`/dev/i2c-1`**, 7-bit slave address **`0x3c`** | Mounted on a separate front display PCB (`R0102`) connected to the mainboard via connector `J5`. Kernel char device **`/dev/isl32360`**. Device tree path observed: `/proc/device-tree/soc/aobus@ff800000/i2c@5000/is3236a@3c`. |
| Stock clock service | `/system/bin/time_show` (`init` service `time_show`) | Renders clock on `/dev/isl32360` and serves stock `AF_UNIX` IPC socket **`/tmp/12778`**. Left running under Hermes so `CLOCK` mode works. |
| Ambient light sensor | `/dev/hx32030` (`hx3203` at I2C `0x44` on `/dev/i2c-1`) | **Light sensor, not the display.** Unused by Hermes display code. (Also note `0x1f` mentioned in a stock boot script is not an ACKing device on this board.) |
| Top RGB status indicator | Linux LED class sysfs: `/sys/class/leds/red/brightness`, `/sys/class/leds/green/brightness`, `/sys/class/leds/blue/brightness` | Driven by PWM brightness values `0..255` (software uses `48` for active channels and `16` for orange's green mix). The software interface addresses **one logical RGB indicator** through three color channels — it is not an indexed addressable ring with per-LED positions. |
| Buttons (GPIO keys via `evdev`) | Kernel input devices **`/dev/input/event0`** (mute button) and **`/dev/input/event2`** (volume `+`, volume `−`, top action button) | Standard `EV_KEY` events. Physical buttons are also accessible when Android userspace services are masked because `evdev` is delivered by the kernel input driver directly to our daemon. |

Two different numeric "brightness" values appear in docs/logs — do not confuse them:
- **Display segment brightness** = `68` (IS31FL3236 PWM channels `0..255` and stock JSON `screen_brightness: 68`).
- **Top RGB indicator LED brightness** = `48` on active channels (`16` green on orange) out of `255`.

---

## 2. Top RGB indicator LED (`led.sh` and daemon)

`led.sh` (`speaker/led.sh`) writes decimal integers into the three sysfs `brightness` files:

| Argument | Red | Green | Blue | Visual color / meaning in Hermes |
|---|---:|---:|---:|---|
| `off` (or unknown default in daemon unmuted) | 0 | 0 | 0 | Off — idle / listening passively for wake word |
| `red` | 48 | 0 | 0 | Red — `ARMED` command capture (`CHIME1`, `FOLLOWUP`) |
| `green` | 0 | 48 | 0 | Green — voice answer playback (`PLAY` / `STATUS` worker) |
| `blue` (or `on`) | 0 | 0 | 48 | Blue — busy / agent processing (`CHIME2` after command accepted) |
| `white` | 48 | 48 | 48 | White — session ready (`SESSION`, `WHITE`) |
| `orange` | 48 | 16 | 0 | Orange — **microphone muted** indicator |

`led.sh` usage and behavior:
- Usage: `led.sh off|red|green|blue|white|orange`. Unknown color prints usage to stderr and exits `2` (never partially changes channels on bad input — it validates `color` before writing sysfs).
- **Mute override:** before its `case`, `led.sh` checks `[ -f "$BASE/mic-muted" ]`. If that file exists, it forces `color=orange`. Consequently, while muted even a remote `CHIME1` or `PLAY` that calls `led.sh red` or `led.sh green` leaves the indicator **orange** (chime/voice audio still plays unless separately blocked).

C++ daemon (`setLed()` in `hermes-control-daemon.cpp`) LED writes:
- Daemon writes `red=48, green=16, blue=0` when muted and `0, 0, 0` when unmuted.
- It calls `setLed()` **only** at daemon initialization and on an actual mute state change (`setMute` is idempotent and returns early when `value == muted()`). It does not continuously poll and overwrite `led.sh` conversation colors.
- Net result of the two cooperating mechanisms:
  - Idle after unmute: LED off.
  - White session: white (set by `control-command.sh` via `led.sh`).
  - Red `ARMED` / blue `BUSY` / green `PLAY`: set by `control-command.sh` via `led.sh` (turned orange instead if `mic-muted` file is present).
  - Mute pressed (`event0`/`116` `value=1`): daemon creates `mic-muted`, sets orange LED, stops mic stream. From then on `mic-muted` also pins `led.sh` to orange.
  - Unmute pressed (`value=0`): daemon removes `mic-muted`, sets LED off, and starts `stream-mic.sh` **only if** night gate allows and `control.pid` is alive running `control-loop.sh` (otherwise LED stays off and stream starts on next `start-wake.sh`).

---

## 3. IS31FL3236 I2C register interface

Both `src/display-segments.c` (`display-segments-armhf`) and `hermes-control-daemon.cpp` talk directly to the chip over I2C using Linux SMBus byte-data `ioctl`s — no flashing, no reboot, no need to unbind the kernel `is31fl32xx` driver:

1. `open("/dev/i2c-1", O_RDWR)` (env override `HERMES_DISPLAY_I2C_DEV`).
2. `ioctl(fd, I2C_SLAVE_FORCE, 0x3c)` — `_FORCE` is required so userspace can address the chip while the kernel driver is attached.
3. Writes via `struct i2c_smbus_ioctl_data` with `read_write = I2C_SMBUS_WRITE`, `size = I2C_SMBUS_BYTE_DATA`, `command = <register>`, `data->byte = <value>`.

### Register map used

| Register address | Role in our code | Value written | Meaning |
|---|---|---|---|
| `0x00` | Shutdown / configuration (`0x00`) | `1` | Normal operation (exit shutdown) |
| `0x01`..`0x24` | PWM registers for channels 1..36 | `0` (clear) or PWM brightness (daemon uses `68`; standalone helper takes `0..255`) | **PWM register address equals channel number**: channel `N` (`1..36`) is register `0x00 + N` (`0x01` = channel 1, ..., `0x24` = channel 36). |
| `0x25` | Update / latch register | `0` | Latches written PWM values to the outputs. Writes to PWM registers take effect only after this latch write. |
| `0x26`..`0x49` | Output enable / LED control registers for channels 1..36 | `1` for all (`0x26` = channel 1 ... `0x49` = channel 36; register = `0x25 + N`) | Enables all 36 output channels (set once at daemon init / each standalone helper run). |
| `0x4a` | Configuration register | `0` | Public Amlogic init sequence value |
| `0x4b` | Configuration register | `1` | Public Amlogic init sequence value |
| `0x4f` | Software reset | **Never written** | Deliberately avoided (resetting disrupts the kernel driver state). |

Init sequence (public Amlogic driver sequence, used verbatim by both our helper and daemon `initializeDisplayHardware()`):
```text
0x00 = 1
0x26..0x49 = 1        (36 registers)
0x4a = 0
0x4b = 1
PWM 0x01..0x24 = 0    (clear all 36 PWM channels, including colon, icons, decimal points)
<write lit segment PWM values>
0x25 = 0              (latch)
```

**Helper vs daemon write pattern:**
- `display-segments-armhf` (standalone CLI) executes the full init + clear + PWM + latch sequence on **every** invocation, so it recovers cleanly from an unknown chip state even after research experiments.
- `hermes-control-armhf --daemon` runs `initializeDisplayHardware()` **only once** at process startup. Thereafter `writeMasks()` only clears PWM channels `1..36`, writes lit segment channels at PWM `68`, and latches `0x25=0`. It never re-runs init per frame and never rewrites unchanged static text — this removes the brightness dip/flicker and race with the clock that older shell loops had.

### Segment-to-I2C channel mapping

Bit numbering of a segment mask: **bit 0 = `a`, bit 1 = `b`, bit 2 = `c`, bit 3 = `d`, bit 4 = `e`, bit 5 = `f`, bit 6 = `g`** (`0x40` = `g` bar alone, `0x3f` = `0`, `0x7f` = `8`). Bit 7 (`0x80`) is not used by Hermes segment writes.

Source of truth: device tree `outN` labels (`0_a`..`3_g` left to right) in the active device tree node. Position 0 is **leftmost** digit, position 3 is **rightmost** digit. Table entries give **I2C channel numbers** (PWM register = same number in hex, e.g. channel `24` = register `0x18`):

| Display position (left → right) | `a` (bit0) | `b` (bit1) | `c` (bit2) | `d` (bit3) | `e` (bit4) | `f` (bit5) | `g` (bit6) | Compact row `{a,b,c,d,e,f,g}` |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| 0 (leftmost, hour tens) | 24 | 27 | 28 | 26 | 22 | 23 | 25 | `{24,27,28,26,22,23,25}` |
| 1 (hour ones) | 33 | 35 | 34 | 31 | 29 | 30 | 32 | `{33,35,34,31,29,30,32}` |
| 2 (minute tens) | 4 | 8 | 7 | 6 | 2 | 3 | 5 | `{4,8,7,6,2,3,5}` |
| 3 (rightmost, minute ones) | 11 | 15 | 14 | 13 | 10 | 9 | 12 | `{11,15,14,13,10,9,12}` |

Other channels:
- Decimal points: `dp_l` = channel **1** (`0x01`), `dp_h` = channel **36** (`0x24`). Both are cleared by Hermes writes.
- Channels **16–21** have no child nodes in the device tree (unpopulated). They are cleared along with all other channels.
- Colon and any clock icon segments are among channels `1..36` and are **always cleared** in Hermes `writeMasks()` / `display-segments-armhf` (we write only the 28 digit segment channels from the table above). Thus Hermes numbers and text never show the clock colon; when stock `time_show` owns the display in `CLOCK` mode, `time_show` controls clock formatting including the colon.

### Supported glyphs and exact masks

Only the 49 characters below have glyphs (`glyph()` returns their mask). Everything else is rejected (`-1` → daemon returns `ERR unsupported glyph`; `display-segments-armhf` exits `2` with `Unsupported text or masks; use at most four ASCII glyphs`).

Note case asymmetries inherited from the verified font: lowercase `r` is supported while uppercase `R` is **not**; uppercase `S` is supported while lowercase `s` is **not**; `O` (`0x3f`) and `o` (`0x5c`) have different masks; `U` (`0x3e`) and `u` (`0x1c`) have different masks.

| Character | Mask (hex) | Bit pattern `gfedcba` (bit0=a shown rightmost) | Character | Mask (hex) | Bit pattern `gfedcba` |
|---|---|---|---|---|---|
| `Space` | `0x00` | `0000000` | `4` | `0x66` | `1100110` |
| `1` | `0x06` | `0000110` | `5` | `0x6d` | `1101101` |
| `I` | `0x06` | `0000110` | `S` | `0x6d` | `1101101` |
| `i` | `0x06` | `0000110` | `Y` | `0x6e` | `1101110` |
| `7` | `0x07` | `0000111` | `y` | `0x6e` | `1101110` |
| `_` | `0x08` | `0001000` | `9` | `0x6f` | `1101111` |
| `u` | `0x1c` | `0011100` | `G` | `0x6f` | `1101111` |
| `J` | `0x1e` | `0011110` | `g` | `0x6f` | `1101111` |
| `j` | `0x1e` | `0011110` | `F` | `0x71` | `1110001` |
| `L` | `0x38` | `0111000` | `f` | `0x71` | `1110001` |
| `l` | `0x38` | `0111000` | `P` | `0x73` | `1110011` |
| `C` | `0x39` | `0111001` | `p` | `0x73` | `1110011` |
| `U` | `0x3e` | `0111110` | `h` | `0x74` | `1110100` |
| `0` | `0x3f` | `0111111` | `H` | `0x76` | `1110110` |
| `O` | `0x3f` | `0111111` | `A` | `0x77` | `1110111` |
| `-` | `0x40` | `1000000` | `a` | `0x77` | `1110111` |
| `3` | `0x4f` | `1001111` | `T` | `0x78` | `1111000` |
| `r` | `0x50` | `1010000` | `t` | `0x78` | `1111000` |
| `N` | `0x54` | `1010100` | `E` | `0x79` | `1111001` |
| `n` | `0x54` | `1010100` | `e` | `0x79` | `1111001` |
| `c` | `0x58` | `1011000` | `B` | `0x7c` | `1111100` |
| `2` | `0x5b` | `1011011` | `b` | `0x7c` | `1111100` |
| `o` | `0x5c` | `1011100` | `6` | `0x7d` | `1111101` |
| `D` | `0x5e` | `1011110` | `8` | `0x7f` | `1111111` |
| `d` | `0x5e` | `1011110` | | | |

(Also supported characters listed together: space, `-`, `_`, `0`–`9`, `A` `a`, `B` `b`, `C` `c`, `D` `d`, `E` `e`, `F` `f`, `G` `g`, `H` `h`, `I` `i`, `J` `j`, `L` `l`, `N` `n`, `O` `o`, `P` `p`, `S`, `T` `t`, `U` `u`, `Y` `y`, `r`.)

Explicitly **unsupported** letters (cannot be displayed):
- Uppercase: `K`, `M`, `Q`, `R`, `V`, `W`, `X`, `Z`
- Lowercase: `k`, `m`, `q`, `s`, `v`, `w`, `x`, `z`
- All punctuation other than space, `-`, `_` (no `.`, `,`, `:`, `!`, `/`).

Practical tip: `"HELLO WORLD"` fails on `W` (`ERR unsupported glyph`); `"HELLO"` succeeds; `"Auto"` uses `A`(0x77) `u`(0x1c) `t`(0x78) `o`(0x5c) → masks `77 1c 78 5c`.

### Text alignment and scrolling

- In `masksForText` (daemon) and `display-segments` (helper), text of length `1..4` is **right-aligned**: padded on the left with spaces to 4 characters. Example: `"90"` → `{0x00, 0x00, 0x6f, 0x3f}` (`  90`); `"Auto"` → `{0x77, 0x1c, 0x78, 0x5c}` (`Auto`).
- `DISPLAY VOLUME` accepts 1–4 characters only (no scrolling; rejected with `ERR volume display` if >4).
- `DISPLAY TEXT` accepts 1–64 characters (after whitespace tokens are joined by single spaces):
  - If `text.size() <= 4`: written once on entry (static, no periodic rewrite).
  - If `text.size() > 4`: initial write draws four spaces, then `processDisplay` scrolls a 4-character window over `"   " + text + "   "` (3 leading spaces and 3 trailing spaces) advancing `scrollOffset` by 1 every **350 ms**, wrapping back to `0` after reaching `tape.size() - 4` (so the last view is 3 trailing spaces + last char → fully wraps back cleanly).

---

## 4. Stock IPC socket `/tmp/12778` and stock protocol helpers

Stock `time_show` listens on Unix domain socket **`/tmp/12778`** (`AF_UNIX`, `SOCK_STREAM`). Every packet starts with 4 magic bytes and a 1-byte command byte:

```text
byte 0..3 : 20 20 01 25          (hex magic header)
byte 4    : command byte
byte 5..  : command payload (binary struct or JSON text, no NUL terminator)
```

Helper sources are in `speaker/helpers/` and cross-compiled by `build-armhf.sh` to `*-armhf` binaries deployed into `/data/hermes/`.

### `stock-display-net-armhf` (`helpers/stock-display-net.c`)

- Usage: `stock-display-net-armhf STATUS AUXILIARY` (both base-0 unsigned integers; exit `2` with usage on bad arg count/format).
- Builds a **13-byte** packet: `[0x20, 0x20, 0x01, 0x25, 0x25]` + `htonl(STATUS)` (4 bytes big-endian) + `htonl(AUXILIARY)` (4 bytes big-endian) — command byte is `0x25` (stock network status notification). Auxiliary `0` is used by Hermes.
- Connects to `/tmp/12778`, writes all 13 bytes, closes. On success prints `stock network status=<STATUS> auxiliary=<AUX>`; on connect failure prints `connect /tmp/12778: <strerror>` to stderr and exits `1` (daemon appends this to `/tmp/hermes-display-ipc.log`).
- Verified state values (`STATUS`, `AUX=0`):
  - `1 0` — **pause stock clock updates**. Daemon calls this automatically (`stockNet(1)`) in `prepareRaw()` when leaving `CLOCK` mode (or while a clock unlock step sequence is still pending) so `time_show` stops overwriting digits while Hermes shows `ARMED`/`BUSY`/`PLAY`/`VOLUME`/`TEXT`/`RAW`.
  - Sequence `2 0` → (1 s) → `3 0` → (1 s) → `6 0` — **unlocks stock clock rendering** after boot or after Cast/hello animation without starting Cast. After this sequence `time_show` updates the clock itself.

Manual test:
```sh
/data/hermes/stock-display-net-armhf 2 0; sleep 1
/data/hermes/stock-display-net-armhf 3 0; sleep 1
/data/hermes/stock-display-net-armhf 6 0
```

### `stock-display-ipc-armhf` (`helpers/stock-display-ipc.c`)

- Usage: `stock-display-ipc-armhf COMMAND_HEX JSON_PAYLOAD` (command `0..255`, JSON payload ≤1000 bytes; exit `2` on invalid args).
- Packet: `20 20 01 25` + `<command byte>` + UTF-8 JSON bytes (`length + 5` bytes total; `write_all` loops on partial writes and `EINTR`).
- Connects to `/tmp/12778`, writes packet once via `write_all`, prints `stock display IPC command=0x.. payload=...` on success, closes. Exit `1` on socket/connect/write error.

Verified JSON commands (JSON nesting matters — stock parser looks up outer keys!):

```sh
# Brightness (screen_brightness is a JSON NUMBER, not a string):
stock-display-ipc-armhf 0x2b '{"aml_screen_bright":{"screen_brightness":68}}'

# Turn screen presentation on (must be nested under aml_screen_switch):
stock-display-ipc-armhf 0x2d '{"aml_screen_switch":{"switch_onoff":"on"}}'
```
- A flat payload like `{"switch_onoff":"on"}` is accepted at transport level (connect + write succeed) but **ignored** by stock `time_show`'s parser because the outer `aml_screen_switch` / `aml_screen_bright` key is missing.
- Daemon `beginClock()` automatically sends `0x2b` with `{"aml_screen_bright":{"screen_brightness":68}}` after completing the `2→3→6` sequence.

### Stock clock byte order observation

In a captured stock clock buffer, leading digits `06 03 03 02` correspond to `23:36` — matching the digit byte order `[minute_ones, minute_tens, hour_ones, hour_tens]` (`06`=6 min-ones, `03`=3 min-tens, `03`=3 hour-ones, `02`=2 hour-tens). That same order is used by `display-write4-armhf`.

---

## 5. Stock `/dev/isl32360` ioctl helper `display-write4-armhf`

`display-write4` (`helpers/display-write4.c`) uses the kernel character device `/dev/isl32360` and the exact ioctl sequence of stock `time_show`'s clock-writing function:

- Opens `/dev/isl32360` with `O_RDWR | O_NONBLOCK`.
- Calls **four ioctls with a pointer to the same 4-byte buffer** in this exact order:
  ```text
  0x40075315
  0x40075314
  0x40075313
  0x40075312
  ```
- Buffer byte order: **byte 0 = minute ones, byte 1 = minute tens, byte 2 = hour ones, byte 3 = hour tens** (i.e. reverse of left-to-right display order).
- Command-line usage: `display-write4-armhf MINUTE_ONES MINUTE_TENS HOUR_ONES HOUR_TENS` (each parsed base-0 integer `0..255`; exit `2` on invalid count/value).

Example — displays **`12:34`** (`minute_ones=4`, `minute_tens=3`, `hour_ones=2`, `hour_tens=1`):
```sh
/data/hermes/display-write4-armhf 4 3 2 1
# stdout: stock digit sequence: 04 03 02 01
```

Cautions:
- **`0x40075322` does not write digits** — it is the brightness/presentation ioctl; our code does not use it for digit writes.
- **Do not use ioctl `0x40075316` (value 1) as a "HELLO" command.** During research that ioctl left the display black. Re-running the normal I2C init + PWM sequence (e.g. `display-segments-armhf 1234 68` or `hermes-control-armhf DISPLAY CLOCK` followed by daemon init) restored the picture. Kernel `kallsyms` shows native functions `show_hello`, `show_hello_func`, `show_emoji` and `emoji_flashing`, but Hermes never calls internal kernel ioctl dispatch for them because full segment/I2C control covers everything we need.

---

## 6. Display states in `hermes-control-armhf --daemon`

All display transitions are serialized in the single daemon event loop (no competing shell animation loops). A `generation` counter increments on every `beginClock()` / `prepareRaw()` and is exposed in `STATUS` as `generation=<N>`. `beginClock()` and `prepareRaw()` also cancel pending clock-step state (`clockStep`) so a delayed clock step `2→3→6` can never fire in the middle of a volume overlay (eliminating the old race where clock briefly flashed between `100` and `Auto`).

| Mode (`STATUS` `display=`) | Trigger (`hermes-control-armhf ...`) | Hardware behavior | Refresh / timeout | `/tmp/hermes-display-state` content |
|---|---|---|---|---|
| `CLOCK` | `DISPLAY CLOCK` (also automatic after transient `VOLUME`/`TEXT`/`RAW` expiry, `start-wake.sh`, `display-control.sh rollback`) | `beginClock()`: schedules `stockNet(2)` immediately on next loop tick, `stockNet(3)` after 1 s, `stockNet(6)` after another 1 s, then `stock-display-ipc-armhf 0x2b` brightness 68. `time_show` renders clock. | Clock steps spaced 1000 ms via monotonic clock (`clockStep` state machine inside `poll` loop, non-blocking to socket clients). | `CLOCK 0` |
| `ARMED` | `DISPLAY ARMED <epoch>` (TCP `CHIME1` sets `now+20`, `FOLLOWUP` sets `now+10`) | `prepareRaw` sends `stockNet(1)` if coming from clock to pause stock clock; writes PWM segments directly. Shows `max(0, param - epoch)` formatted `%04d` (clamped `0..9999`), so leading zeros are shown (`0019`). | Re-rendered every 1000 ms. `displayExpires = 0` → **does not self-expire**; stays until next command (`CHIME2`, `IDLE`, `WHITE`, etc.). | `ARMED <epoch>` |
| `BUSY` | `DISPLAY BUSY <epoch>` (TCP `CHIME2` passes `date +%s`) | Pauses stock clock; shows elapsed seconds `max(0, now - param)` as `%04d` (`0000`, `0001`, ... up to `9999`). | Re-rendered every 1000 ms. **Does not self-expire.** | `BUSY <epoch>` |
| `PLAY` | `DISPLAY PLAY <param>` (set by `control-command.sh` worker during `PLAY`/`STATUS`) | Pauses stock clock; cycles 4-digit zero-padded patterns `0001` → `0010` → `0100` → `1000` → `0001` ... (`numberText` pads with leading zeros). | Advances every **500 ms**. Does not self-expire; next command (`WHITE`/`SESSION`/`IDLE`) transitions away. | `PLAY <param>` |
| `VOLUME` | `VOLUME UP`/`DOWN`/`SET` (auto via `showVolume()`: `Auto` or manual number, 2 s), `DISPLAY VOLUME <sec> <text>` (`1..60` s), or holding action button 139 | Pauses stock clock; writes masks at PWM 68 (right-aligned, no leading zeros for volume numbers: `number` shown via `std::to_string` in `showVolume`, so `90` → `  90`). | Transient timeout `sec` seconds (`showVolume` uses 2 s). On expiry `beginClock()` restores clock. | `VOLUME <text> <expiry_epoch>` |
| `TEXT` | `DISPLAY TEXT <sec> <text>` (TCP `TEXT <sec> <words...>`) | Pauses stock clock; static right-aligned write if ≤4 chars (written once, no periodic I2C traffic), or 350 ms scroll if >4 chars. | Transient timeout `sec` (`1..60` s), then `CLOCK`. | `TEXT <text> <expiry_epoch>` |
| `RAW` | `DISPLAY RAW <sec> <m0> <m1> <m2> <m3>` (TCP `DISPLAY_RAW`) | Pauses stock clock; writes the 4 raw segment masks (`& 0x7f`). | Transient timeout `sec` (`1..60` s), then `CLOCK`. | `RAW <expiry_epoch>` |

**Action button hold override:** while physical top button (`event2`, `139`) is held (`actionVolumeHeld = true`), if display is in `VOLUME` mode the daemon continuously extends `displayExpires` to `now + 5000` ms (refreshed on every 25 ms display tick) and updates the displayed snapped `auto_target` whenever it changes (e.g. auto-volume updates while holding). If the button release event were ever lost, display still auto-expires 5 s after the last hold refresh. On normal release (`value == 0`), `actionVolumeHeld` clears and `showVolume()` shows `Auto`/manual level for 2 s before returning to clock.

### Compatibility wrapper `display-control.sh`

Wraps the local Unix socket for legacy call sites (`control-command.sh`, `night-guard.sh`, user scripts):

| Command | Maps to |
|---|---|
| `display-control.sh set CLOCK` | `hermes-control-armhf DISPLAY CLOCK` |
| `display-control.sh set ARMED <epoch>` (`BUSY`, `PLAY` same; default value `date +%s` if omitted) | `hermes-control-armhf DISPLAY <STATE> <value>` |
| `display-control.sh set VOLUME <text>` | `hermes-control-armhf DISPLAY VOLUME 2 <first-token-of-text>` (fixed 2 s; takes only first space-separated word) |
| `display-control.sh set TEXT <text>` | `hermes-control-armhf DISPLAY TEXT 2 <first-token-of-text>` (fixed 2 s, first word only — for multi-word or custom duration use `hermes-control-armhf DISPLAY TEXT <sec> <words...>` or TCP `TEXT <sec> <words...>` directly) |
| `display-control.sh status` | Prints daemon `STATUS`, `time_show=<init state>` and current `/tmp/hermes-display-state` |
| `display-control.sh ensure-daemon` / `rollback` | Runs `hermes-control-daemon.sh ensure` then `DISPLAY CLOCK` |
| `display-control.sh expire-volume ...` | No-op (`exit 0`); timeout handled inside daemon |

Unknown display state prints `Unknown display state: ...` and exits `2`.

### Standalone fallback `display-loop.sh` (not for production)

`display-loop.sh` is kept only as a standalone diagnostic/fallback script. It polls `/tmp/hermes-display-state` every 1 s:
- `ARMED` / `BUSY` / `CLOCK` / `PLAY` compute an integer value (`hour*100+minute` for clock) and write digits via `display-write4-armhf d0 d1 d2 d3` every second (historically a cached write left a stale minute on hardware, so fallback loop writes every second).
- `VOLUME` writes `display-segments-armhf "$text" 68`.
- **Never run it alongside `hermes-control-armhf --daemon`** — both write the same display hardware. If you test it manually without the daemon, pause stock clock first (`stock-display-net-armhf 1 0`) and restore clock afterwards (`display-control.sh rollback` or restart daemon `DISPLAY CLOCK`).

---

## 7. Physical buttons and input events

### Input event format and service architecture

- Linux `evdev` delivers `struct input_event` records. On 32-bit ARM (speaker) `sizeof(struct input_event) == 16` (8-byte `timeval` + `uint16 type` + `uint16 code` + `int32 value`); on x86_64 it is 24 bytes, which is why our C helpers explicitly check for 16 bytes and exit `2` on 64-bit hosts.
- Event type for keys is `EV_KEY` (`type == 1`). `event.value` meanings: `1` = press, `0` = release (or unlatch for latching switch), `2` = autorepeat (held repeat).
- Stock `input_service` is masked (bind-mounted to `hermes-noop_idle`), so it does **not** consume or react to button 116 with spoken stock prompts. Kernel `/dev/input/event0` and `/dev/input/event2` remain fully active and are opened **directly** by `hermes-control-armhf --daemon` (`O_RDONLY | O_NONBLOCK`, `FD_CLOEXEC` set so spawned child processes never inherit input fds).
- `panel_service` remains running per board bring-up; our daemon does not depend on `input_service` for evdev events. `STATUS` reports `inputs=1` only when **both** `event0` and `event2` are open. If either fails to open or hits EOF/read error, daemon closes that fd, clears `actionVolumeHeld`, and retries opening missing fds every **5000 ms**.

### Verified key mapping

| Device node | `EV_KEY` code (dec / hex) | Kernel key macro | Physical button | `value` handling | Action performed by C++ daemon |
|---|---|---|---|---|---|
| `/dev/input/event0` | `116` (`0x74`) | `KEY_POWER` | Mute switch (mechanical latching push-button) | `value == 1` → `setMute(true)`; `value == 0` → `setMute(false)`; `value == 2` ignored | Mute/unmute microphone and PCM stream (details in section 7.1). |
| `/dev/input/event2` | `115` (`0x73`) | `KEY_VOLUMEUP` | Volume `+` | `value == 1` only (no hold repeat, `0` and `2` ignored) | `volumeUp()` (+10 manual; `100`→`AUTO`; stays `AUTO` in `AUTO`; shows volume display 2 s). |
| `/dev/input/event2` | `114` (`0x72`) | `KEY_VOLUMEDOWN` | Volume `−` | `value == 1` only | `volumeDown()` (from `AUTO` → manual `100`; manual `−10` down to `0`; shows volume display 2 s). |
| `/dev/input/event2` | `139` (`0x8b`) | `KEY_MENU` | Main top action button | `value == 1` on press; `value == 0` on release (only if `actionVolumeHeld`); `value == 2` ignored | Press: `night-guard.sh grant` (night exception duration `HERMES_NIGHT_GRANT_SECONDS`, default 1800 s — no-op during day or when `night-until` not needed) + show numeric `auto_target` while held. Release: show `Auto` or manual level for 2 s. Does **not** mute or change volume level by itself. |

Other notes verified in bring-up:
- Volume buttons and the action button never change microphone mute state; volume buttons and mute do not create night-gate grants (except action button 139 which grants night override on press).
- Mute button is latching physically: click 1 latches closed (GPIO low, single event `code=116 value=1`), click 2 unlatches open (GPIO high, single event `code=116 value=0`). It does **not** emit a standard `1`-then-`0` press/release pair per click.
  - Early logic that toggled blindly on `value == 1` only ignored unlatch clicks (`value == 0`) and forced users to click twice every other time.
  - Mapping explicit physical state (`value == 1` → `true`, `value == 0` → `false`) plus an idempotent `setMute()` guarantees **one physical click always produces the matching state**, never a double-toggle.

### 7.1 Mute and unmute pipeline control details (`setMute`)

`setMute(value)` in `hermes-control-daemon.cpp` (also called by local `MUTE` socket commands and TCP 8767 `MUTE` commands):

- If `value == muted()` (checks existence of `/data/hermes/mic-muted`): returns immediately with **no** side effects (no stream restart, no LED churn).
- On **mute** (`setMute(true)`):
  1. Writes `/data/hermes/mic-muted` atomically (`"1\n"`, mode `0600`, temp file + `rename`).
  2. Sets orange LED (`48/16/0`) immediately **before** touching audio processes (minimizes perceived button-to-LED latency).
  3. `stopStream()`:
     - Reads `stream.pid`. If that PID is alive and its `/proc/<pid>/cmdline` contains `stream-mic.sh`, sends `SIGKILL` to its **process group** (`kill(-pid, SIGKILL)`) and to the PID. `stream-mic.sh` was started via `spawnDetached` which called `setsid()`, so it is a session/process-group leader and non-job-control `/bin/sh` places its subshells, `arecord`, `auto-volume-local-armhf` and `nc` in that same process group — one group kill tears down the whole pipeline cleanly without orphans.
     - Also scans `/proc` for stragglers matching `BASE/stream-mic.sh`, `BASE/auto-volume-local-armhf`, or `arecord` processes whose cmdline contains `HERMES_ALSA_CAPTURE_DEVICE` (default `hw:0,3`), killing them (`SIGKILL`). Skips its own PID.
     - Unlinks `stream.pid`.
  - **`control-loop.sh` (TCP port 8767) is NOT stopped on mute.** The server can still send commands (`MUTE 0` to unmute, `VOLUME_SET`, `IDLE`, etc.) to a muted speaker.
  - Local socket `MUTE` replies `OK muted=1` (or `OK muted=0` on unmute) and exits client with code `0`.
- On **unmute** (`setMute(false)`):
  1. Unlinks `/data/hermes/mic-muted`.
  2. Sets LED off (`0/0/0`).
  3. Calls `startStreamIfAllowed()`:
     - Runs `BASE/night-guard.sh allowed` (must exit `0`).
     - Reads `control.pid` (must be alive and `/proc/<pid>/cmdline` contain `control-loop.sh` — prevents unmute from starting microphone when voice service was intentionally stopped).
     - Checks `stream.pid` is not already a live `stream-mic.sh` (no duplicate streams).
     - Spawns `BASE/stream-mic.sh` detached (`setsid`, stdio to `/tmp/hermes-stream.log`, stdin `/dev/null`) and writes new `stream.pid`.
  - Replies `OK muted=0`.

On `start-wake.sh` when `mic-muted` already exists (e.g. speaker rebooted while muted): `start-wake.sh` still starts `control-loop.sh` (port 8767 remains reachable), skips starting `stream-mic.sh`, and sets orange LED via `led.sh orange`.

---

## 8. Input helper binaries and safe diagnostics

### `input-key-listener-armhf` (fallback / standalone helper, `src/input-key-listener.c`)

- Usage: `input-key-listener-armhf DEVICE KEY_CODE COMMAND [ARGS...]`
- Checks `sizeof(struct input_event) == 16` (ARM32 only, exit `2` otherwise).
- Opens `DEVICE` blocking `O_RDONLY` (without `EVIOCGRAB` — non-exclusive reader). Reads whole 16-byte events with `read_full` (handles partial reads and `EINTR`).
- Filters `event.type == EV_KEY && event.code == KEY_CODE`. Triggers when `value == 1`, or also `value == 0` if environment variable `HERMES_KEY_TRIGGER_RELEASE=1` is set (`value == 2` autorepeat never triggers).
- On match: prints `matched EV_KEY <code> value=<v>` (`fflush(stdout)`), `fork()`s and `execv(COMMAND, ...)` with `ARGS...`, and `waitpid()`s (looping on `EINTR`) until child exits **before reading next input event** (serializes command execution; kernel evdev ring buffers events that arrive meanwhile).
- Startup banner: `listening <DEVICE> for EV_KEY <code> -> <COMMAND>` (flushed immediately).
- Exits `1` on open/read/exec-child failure (`exec` failure in child prints error and `_exit(1)` — parent continues listening).

**Why our C reader replaced shell `dd | hexdump` pipelines historically:** `hexdump` in a pipe uses block-buffered stdio output (typically 4 KiB), so single 16-byte key events sat in userspace stdio buffer and appeared "not to fire" until kilobytes accumulated. Reading binary `struct input_event` directly in C with `read()` and `fflush` has zero stdio input buffering delay.

**When `HERMES_KEY_TRIGGER_RELEASE=1` matters:** for a latching switch if the `COMMAND` itself is a blind `toggle` (like legacy `mute-guard.sh toggle`), both `value=1` and `value=0` represent separate physical clicks. The current C++ daemon does not use this env var because it maps `value` to explicit mute state instead of toggling.

**Never run alongside the daemon on the same keys:** Linux `evdev` broadcasts events to **all** non-grabbing open file descriptors. So running `input-key-listener-armhf` concurrently with `hermes-control-armhf --daemon` does not "steal" events away from the daemon — instead **both receive every event and execute duplicate actions** (one press of mute toggles twice returning to original state, one volume press steps twice). `hermes-control-daemon.sh ensure` proactively kills legacy pidfile listeners (`mute-input.pid`, `night-input2.pid`, `volume-up.pid`, `volume-down.pid`, `display.pid`) only after verifying their `/proc/<pid>/cmdline` matches expected patterns.

### `input-event-logger-armhf` (diagnostic logger, `helpers/input-event-logger.c`)

- Usage: `input-event-logger-armhf` (no arguments).
- Opens `/dev/input/event0` through `/dev/input/event4` non-blocking (`O_RDONLY | O_NONBLOCK`, no grab). Prints `listening /dev/input/eventN` for each opened device (or `open ... failed: ...` for devices that don't exist).
- Blocks in `poll()` and prints every event on any device with `fflush(stdout)` after every single line (never loses lines to block buffering when piped to `nc` or redirected to a file):
  ```text
  event0 type=1 code=116 value=1 sec=... usec=...
  ```
- Uses 16-byte `input_event` check (exits `2` on non-ARM32). Stop with `Ctrl-C` / `kill`. Since it never grabs devices and executes no commands, it can be used briefly alongside the daemon to observe raw button codes/values without duplicating actions.

### `is31fl3236-dump-armhf` (read-only register dump, `helpers/is31fl3236-dump.c`)

- Opens `/dev/i2c-1`, `I2C_SLAVE_FORCE` `0x3c`, reads registers **`0x00` through `0x4f`** using SMBus `I2C_SMBUS_BYTE_DATA` reads.
- Prints `reg value` in hex (`%02x %02x\n`), 80 lines total (or exits `1` on first read error with `read 0x..: <strerror>`).
- **Never writes to the chip** — completely safe to run anytime to inspect current PWM values (`0x01..0x24`) and LED-enable registers (`0x26..0x49`) when debugging why segments appear dim or stuck. Note: opening i2c bus with `I2C_SLAVE_FORCE` does not disturb the daemon; avoid running heavy writes concurrently, read-only dump is fine.

---

## 9. Testing display without audio and rollback

You can exercise all display states without playing any audio or touching voice sessions:

```sh
# Local CLI via daemon Unix socket:
/data/hermes/hermes-control-armhf DISPLAY CLOCK
/data/hermes/hermes-control-armhf DISPLAY TEXT 5 Auto
/data/hermes/hermes-control-armhf DISPLAY TEXT 10 HELLO          # scrolls (5 chars > 4)
/data/hermes/hermes-control-armhf DISPLAY RAW 3 0x77 0x1c 0x78 0x5c   # "Auto" via raw masks
/data/hermes/hermes-control-armhf DISPLAY VOLUME 3 90
/data/hermes/hermes-control-armhf DISPLAY BUSY "$(date +%s)"
/data/hermes/hermes-control-armhf DISPLAY ARMED "$(( $(date +%s) + 20 ))"

# Or compatibility wrapper:
/data/hermes/display-control.sh set BUSY "$(date +%s)"
/data/hermes/display-control.sh set CLOCK 0
/data/hermes/display-control.sh rollback

# Direct hardware helper (bypasses daemon state machine - test only when daemon idle or stopped):
/data/hermes/display-segments-armhf 'AUto' 68
# Masks 0x77(A) 0x3e(U) 0x78(t) 0x5c(o) -> "AUto"; 0x1c is lowercase 'u' -> "Auto":
/data/hermes/display-segments-armhf '@0x77,0x1c,0x78,0x5c' 68
```

To restore normal clock display at any time without reboot, without starting Cast and without flashing anything:

```sh
/data/hermes/display-control.sh rollback
# Equivalent direct daemon command:
/data/hermes/hermes-control-armhf DISPLAY CLOCK
```

If the C++ daemon itself is stopped and you only want stock `time_show` clock back manually:
```sh
if ! getprop init.svc.time_show | grep -q running; then start time_show; fi
/data/hermes/stock-display-net-armhf 2 0; sleep 1
/data/hermes/stock-display-net-armhf 3 0; sleep 1
/data/hermes/stock-display-net-armhf 6 0
/data/hermes/stock-display-ipc-armhf 0x2b '{"aml_screen_bright":{"screen_brightness":68}}'
```
(Prefer `display-control.sh rollback` in normal operation because it uses the daemon's serialized sequence and brightness command.)

To verify physical buttons safely:
- Run `input-event-logger-armhf` briefly and click each button — confirm codes `116` on `event0` (alternating `value` 1 and 0) and `115`/`114`/`139` on `event2` (`value` 1 on press, 0 on release).
- Then press mute once physically: `mute-guard.sh status` should show `muted=1 listener=1`, LED orange (`cat /sys/class/leds/red/brightness` = 48, green = 16, blue = 0), no `stream-mic.sh` running; press once again: `muted=0`, LED follows current state, `stream-mic.sh` running when voice service is active. Daemon log `/tmp/hermes-control-daemon.log` records `mute=1` / `mute=0` lines with epoch timestamps.
