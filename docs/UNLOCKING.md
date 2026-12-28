# Unlocking, Rooting, Backing Up, and Securing the Xiaomi L05G Speaker

This guide explains how to open a **Xiaomi Mi Smart Speaker Lite (`L05G`)** (sold in some regions under
Xiaomi Smart Speaker / Cast branding; board `axg_s420_v1_gva`, PCB family `AS05x`, Amlogic AXG SoC,
ARMv7 32-bit) into a rooted speaker you control, how to back up its flash **before** changing
anything persistent, and how to replace insecure passwordless SSH with **key-only ECDSA SSH**.

For installing and running the Hermes voice assistant software after you have SSH and root,
see **[`../speaker/README.md`](../speaker/README.md)** and **[`docs/SPEAKER.md`](SPEAKER.md)**.
The command-line tools referenced here live in **`../unlock/`**
(short summary and safety rules: [`../unlock/README.md`](../unlock/README.md)).

![Annotated L05G PCB showing test points and UART location](images/board-testpoints.jpg)

*Annotated board photo in this repository (`docs/images/board-testpoints.jpg`). Always cross-check
silkscreen labels `TP63` and `TP65` on your own PCB before applying power.*

---

## Table of contents

1. [What you get](#1-what-you-get)
2. [Risks, warranty, legality, and privacy warnings](#2-risks-warranty-legality-and-privacy-warnings)
3. [What was verified (and how to read confidence labels)](#3-what-was-verified-and-how-to-read-confidence-labels)
4. [Hardware needed and opening the speaker](#4-hardware-needed-and-opening-the-speaker)
5. [UART wiring and terminal software](#5-uart-wiring-and-terminal-software)
6. [Golden rules before you touch anything](#6-golden-rules-before-you-touch-anything)
7. [Method A — Non-persistent root in RAM (recommended first try, zero flash writes)](#7-method-a--non-persistent-root-in-ram-recommended-first-try-zero-flash-writes)
8. [Getting backups off the speaker](#8-getting-backups-off-the-speaker)
9. [Method B — Persistent root + SSH via the `/system` overlay](#9-method-b--persistent-root--ssh-via-the-system-overlay)
10. [SSH security deep dive — why stock key login failed and why `-B` is dangerous](#10-ssh-security-deep-dive--why-stock-key-login-failed-and-why--b-is-dangerous)
11. [Hardening SSH to key-only ECDSA (`harden_ssh.sh` + `verify_ssh.py`)](#11-hardening-ssh-to-key-only-ecdsa-harden_sshsh--verify_sshpy)
12. [Copying files to/from the speaker (no SFTP, no `scp` by default)](#12-copying-files-tofrom-the-speaker-no-sftp-no-scp-by-default)
13. [OTA updates and `update_engine` — trade-offs, no hidden loops](#13-ota-updates-and-update_engine--trade-offs-no-hidden-loops)
14. [Unbrick and recovery notes](#14-unbrick-and-recovery-notes)
15. [Credits, licenses, and related community projects](#15-credits-licenses-and-related-community-projects)

- Companion guide (no disassembly on supported build): **[`UNLOCKING-WIFI.md` — Wi-Fi software root](UNLOCKING-WIFI.md)** (`unlock/wifi/`, verified build `1.52.272222`)

---

## 1. What you get

After completing this procedure on your own speaker, you can have:

- **A root shell (`uid=0`) over UART** without writing anything to NAND flash (Method A). Because U-Boot
  environment changes are never saved to flash (`saveenv` is never used), simply unplugging and
  reconnecting the speaker's power adapter returns it to a completely stock boot.
- **Persistent root startup hooks and key-based SSH on TCP port 2222** (Method B + SSH hardening),
  stored on the persistent UBIFS filesystem (`mtd7`, `/data` and `/cache`), with no modification
  to any squashfs image or NAND partition in flash.
- **Full, verified backups of MTD partitions `mtd0`–`mtd7`** (Linux data-area dumps plus a bit-accurate
  U-Boot raw `mtd0` dump including OOB/spare bytes and bad-block markers), with SHA-256 manifests.
- **A clean foundation to install the open Hermes speaker software** into `/data/hermes` on persistent
  UBIFS storage. See [`../speaker/README.md`](../speaker/README.md) and [`SPEAKER.md`](SPEAKER.md)
  for the Hermes daemon, audio, wake-word, and server components.

This guide documents the **two UART-based methods** below. In addition, for stock firmware build
`1.52.272222` there is a **third way that requires no UART and no opening of the case at all**:

- **Method W (Wi-Fi-only software root) — companion guide [`UNLOCKING-WIFI.md`](UNLOCKING-WIFI.md), tool [`../unlock/wifi/`](../unlock/wifi/):**
  over stock Wi-Fi/Cast (using public unpatched Chromium 86 vulnerabilities `CVE-2021-30599` and
  `CVE-2021-38002` on `cast_build_revision` `1.52.272222`) it obtains `uid=0` and installs persistent
  **key-only ECDSA Dropbear (`-s`, never `-B`) on TCP port `2222`** via `/data/ssh` and a single overlay
  `insert_modules.sh` hook line, with `unset ANDROID_PROPERTY_WORKSPACE` (so `build.prop` is never modified).
  It backs up nothing automatically — run `backup_partitions.py` over that SSH right afterwards (§8.2).
  Once installed, it survives OS reboots automatically and is removable with verified clean rollback
  (`uninstall --yes` / `--rollback`). Because exploitation uses a probabilistic UAF heap reclaim, retries
  (`--attempts`) and occasional automatic browser restarts are normal — measured rates are documented in
  [`UNLOCKING-WIFI.md`](UNLOCKING-WIFI.md).
- **Method A (non-persistent, RAM-only UART/U-Boot) — safest. Zero flash writes.** Best first try over UART
  on any build, or when Wi-Fi root is unavailable/blocked.
- **Method B (persistent `/system` overlay)** — persistent root + SSH via `/system` overlay `build.prop`
  and `insert_modules.sh`. Touches only overlay files on UBIFS, never raw NAND flash images, and is
  reversible — but is a persistent modification and carries the risks described below.

---

## 2. Risks, warranty, legality, and privacy warnings

> **Read this entire section before opening the speaker.**

### Warranty, brick, and liability disclaimer

- Opening the speaker housing and soldering or clipping leads to test points **may void your
  warranty**. You do this entirely at your own risk.
- **Software mistakes can brick hardware.** Most specifically:
  - flashing or erasing the wrong MTD partition (especially `mtd0` `bootloader`, `mtd1`, `mtd3` `boot`);
  - running `saveenv` with broken `bootargs` (saved bad environment persists across power cycles!);
  - restoring a raw+OOB NAND dump with an incompatible write command or wrong OOB layout;
  - restoring **another speaker's `mtd6` (`factory`)** onto your unit (destroys your factory
    calibration/MAC provisioning);
  - losing power or corrupting overlayfs metadata during a write.
- The software and instructions here are provided **"as is", without warranty of any kind**. The
  authors and contributors are not liable for bricked devices, data loss, or voided warranties.

### Legal and license responsibility

- Rooting **your own hardware** for interoperability and running your own software may be lawful in
  many jurisdictions, **but laws and contracts vary by country and situation**. You are solely
  responsible for complying with applicable laws, Xiaomi/Google terms of service, license terms of
  proprietary firmware components, and your Mi/Home/Google account rules.
- This repository **does not redistribute Xiaomi or Google proprietary firmware files or binaries**
  (no stock `build.prop` file, no stock `dropbearmulti`/`busybox` binaries). Commands in this guide
  derive overlay copies **from your own device's flash** on your own device.
- Rooting, factory resets, or overlay modifications can affect stock cloud services (Google Cast,
  Mi Home / XiaoAI pairing). Hermes operation in this project does **not** require Mi Home pairing,
  but you should expect stock cloud functionality to change or stop if you disable stock services.

### Privacy warning: backups are secrets — never publish them

Partition backups contain **device-unique and personal data**, not just generic firmware:

- **`mtd6` (`factory`, `/dev/ubi6_0` mounted at `/factory`)** contains **Wi-Fi RF calibration data,
  MAC addresses, and factory provisioning/keys**.
- **`mtd7` (`data`, mounted at `/data` and `/cache`)** contains **saved Wi-Fi SSIDs and passwords
  (e.g. `wpa_supplicant.conf`), device serial identifiers, Xiaomi account tokens/keys (such as
  `didkey`-style device tokens and Miio tokens), Google Cast state/credentials, SSH keys, and
  potentially personal voice recordings or logs** stored in `/data/hermes`.
- Kernel command lines and build property dumps can also embed device tokens.

Therefore:

1. **Never upload partition dumps (`mtd*.bin`), raw logs of full backups, or overlay dumps to GitHub,
   public pastebins, or GitHub issues.** If you ask for help, share **only small, hand-checked text
   excerpts** with IPs, serials, MACs, SSIDs, and tokens removed.
2. **Keep backups offline** (an encrypted external drive or encrypted archive) in at least **two**
   separate physical locations, outside any public Git repository. Never set `--out` to a directory
   inside a Git working tree.
3. **Backups are unit-specific.** Never flash another unit's `mtd6` (`factory`) or `mtd7` (`data`) onto
   your speaker, and never give your `mtd6` to someone else (it contains your Wi-Fi calibration and MACs).

---

## 3. What was verified (and how to read confidence labels)

To be transparent about what is proven versus what is inferred, this guide labels claims as:

- **[HW-VERIFIED]** — observed read-only on the project's own speaker or verified against its flash layout.
- **[QEMU-VERIFIED]** — verified by executing the speaker's *actual* ARM binaries
  (`dropbearmulti`, `libc_stubs.so`, `libglibc_bridge.so`, libc, and `sshd_keys`) under
  `qemu-arm-static` with real OpenSSH client login attempts, or by inspecting its disassembly.
- **[MOCK-TESTED]** — automated logic (serial state machine, parsers, backups, hardening script)
  verified with scripted mocks and tests, not on live hardware in that exact end-to-end run.
- **[REASONED — verify on your unit]** — deduced from verified components but the full combined
  sequence has not been re-executed on a virgin speaker. Instructions say how to confirm safely.

### Verified firmware identity

All hardware facts below were checked on a unit running:

- Firmware / `ro.build.display.id`: **`OPENMASTER.1.52.40`**
- Build number (`firmware_build_number`): **`138277`** (`system_build_number` family `1.52.40`; Cast reports a `272222`-style string)
- `ro.product.model`: **Mi Smart Speaker Lite** (Cast self-identifies as `Mi Smart Speaker Lite 2021`)
- Board target in U-Boot prompt: **`axg_s420_v1_gva`**
- Release channel in stock `build.prop`: **`ro.product.release.track=stable-channel`**
- PCB family: **`AS05x`** (`AS05G` on our board). SoC is Amlogic AXG (A113X family, 4× Cortex-A53,
  little-endian ARMv7 userspace), 512 MiB RAM. Power supply is the **original 12 V 1 A external adapter**.

> **Other firmware builds may differ.** Partition layouts, kernel config, Dropbear build flags/offsets,
> and mount arrangements can differ across firmware versions and production batches (community units
> with `1.52.272222`/`272222` builds exist). **Always run `cat /proc/mtd`, `cat /proc/mounts`, and
> `printenv` yourself and compare before writing anything.** Never assume offsets or binary patch
> locations from another model or firmware version apply to yours.

### Verified `/proc/mtd` layout [HW-VERIFIED]

On `OPENMASTER.1.52.40` (build `138277`), `cat /proc/mtd` reported erase size `0x00020000` (128 KiB):

| MTD device | Size in `/proc/mtd` (hex) | Bytes / MiB | Name in `/proc/mtd` | Role and mount layout on normal boot |
|---|---|---|---|---|
| `mtd0` | `00200000` | 2,097,152 B / 2 MiB | `"bootloader"` | Bootloader / U-Boot area. **Never flash.** |
| `mtd1` | `00800000` | 8,388,608 B / 8 MiB | `"tpl"` | Partition named `tpl` (boot/storage related). Left untouched. |
| `mtd2` | `00a00000` | 10,485,760 B / 10 MiB | `"recovery"` | Recovery image partition. Left untouched. |
| `mtd3` | `00c00000` | 12,582,912 B / 12 MiB | `"boot"` | Kernel + initramfs (ramfs unpacked at boot to `/`, includes `/init` and `/sbin/busybox`). Left untouched. |
| `mtd4` | `01000000` | 16,777,216 B / 16 MiB | `"system"` | Squashfs system image. Mounted at `/system.ro` and overlaid on `/system`. Never modified on flash. |
| `mtd5` | `04400000` | 71,303,168 B / 68 MiB | `"chrome"` | Cast/Chrome squashfs image, mounted at `/chrome` (with `/cache/.chrome.overlay` upperdir on our unit). Left untouched. |
| `mtd6` | `00400000` | 4,194,304 B / 4 MiB | `"factory"` | UBIFS volume `/dev/ubi6_0` mounted at `/factory`. **Factory Wi-Fi calibration, MACs, provisioning.** |
| `mtd7` | `08200000` | 136,314,880 B / 130 MiB | `"data"` | UBI/UBIFS storage (`/dev/ubi7_0` on normal boot) holding `/cache` and `/data` content and `/system` overlay upperdir. |

### Verified mount and persistence layout [HW-VERIFIED]

- Root filesystem **`/` is `rootfs` (`ramfs`) mounted `rw`**. It is unpacked from the `boot` initramfs
  into RAM on **every** boot. Anything created in `/` — including `/.ssh` and `/etc/dropbear` — **vanishes
  on reboot**.
- **`/data` and `/cache` are persistent UBIFS on `mtd7`** (backing MTD device `mtd7`). Both survive reboot.
  On normal boot `/proc/mounts` shows the UBI volume device **`/dev/ubi7_0`**.
- On the project unit (and consistent with its mount layout), mounting the `mtd7` UBIFS volume directly
  in a ramfs shell shows its root containing **`.data/`**, **`.system.overlay/`**, and **`.chrome.overlay/`**:
  - the root of that UBIFS volume corresponds to **`/cache`** (`/cache/.system.overlay` is literally the
    `upperdir` of the `/system` overlayfs);
  - the **`.data/` subdirectory inside that UBIFS root corresponds to `/data`** on normal boot — proven by
    files written in ramfs to `<ubifs_mount>/.data/ssh/dropbear.log` appearing at `/data/ssh/dropbear.log`
    on normal boot.
  - **Verify this mapping on your own unit** before editing offline (commands in Method B show how).
- **`/system` overlay**: `overlay` mounted on `/system` with
  `upperdir=/cache/.system.overlay, workdir=/cache/.system.work` (on the `/dev/ubi7_0` UBIFS store).
  Lower squashfs is also mounted read-only at `/system.ro`.
- **`/bin` is a symlink to `/system/bin`** (confirmed by bind mounts on `/bin/mute_service` appearing in
  `/proc/mounts` at `/system/bin/mute_service`). On our unit `/usr/bin/insert_modules.sh` and
  `/system/usr/bin/insert_modules.sh` both resolved to the same overlay file (`/usr` resolving into
  `/system/usr`); **always confirm with `readlink -f` and `/proc/mounts` on your device** (Section 9).
- On the Hermes project unit specifically, `/proc/mounts` also shows **file bind overlays** (added by the
  project to mask stock microphone/Cast binaries without modifying squashfs) on
  `/system/bin/mute_service`, `/system/bin/input_service`, `/chrome/bin/iot_audio_capture`, and
  `/chrome/cast_cli`. **A completely stock/virgin unit will not have those project bind overlays.**

---

## 4. Hardware needed and opening the speaker

### Required tools and parts

- **3.3 V USB-to-UART adapter** (e.g. CP2102, CH340, FT232, or Silicon Labs CP210x class USB-UART bridge).
  It **must** use **3.3 V TTL logic levels**.
  > **Never use a 5 V UART adapter.** 5 V TTL signals on TX can permanently damage the SoC's UART input
  > pin. Set any voltage jumper on the adapter to **3.3 V** and verify with a multimeter before connecting.
- **Three jumper wires** (plus GND — three wires total: TX, RX, GND). Optionally, if you solder to the
  test pads for a reliable connection, a fine-tip soldering iron and a tiny amount of solder (or a
  steady non-conductive probe holder — do not short adjacent pads).
  - You can often **hold spring-loaded probes/pogo pins** on the round pads without soldering for a
    read-only UART session; solder only if you are comfortable doing so cleanly.
- **Original 12 V DC power supply** for the speaker.
  - **Do NOT connect the UART adapter's VCC / 3V3 / 5V pin to the speaker.** Power the speaker *only* from
    its own external PSU. Connecting VCC from the adapter can back-feed regulators and damage both devices.
- Small Phillips screwdrivers, a plastic spudger/guitar pick for prying clips, ESD precautions (anti-static
  wrist strap or grounded mat), and a multimeter.

### Opening the housing safely

1. **Unplug the 12 V power supply from the wall and from the speaker first.** Never open or touch the
   board while connected to mains power. Leave the speaker unplugged for several minutes so internal
   capacitors can discharge.
2. Remove the rubber base pad / feet on the bottom of the enclosure to expose the screws (if present on
   your revision) or release the bottom cover clips with a plastic spudger. Do not force metal tools
   near the PCB.
3. Lift the speaker top cover / internal assembly out carefully — **ribbon cables and speaker wires**
   connect internal modules. Support the internal frame so cables are not pulled loose. Disconnect
   internal plugs only if necessary and note their orientation.
4. Identify your PCB marking (`AS05G` on the verified unit) and locate silkscreen **`TP63`** and **`TP65`**
   before attaching anything. Refer to the annotated photo `images/board-testpoints.jpg`.

### Where TP63 and TP65 are

Verified for our board (and matching the public L05G UART pinout shared in
[`duhow/xiaoai-patch` issue #38](https://github.com/duhow/xiaoai-patch/issues/38), comment by user *ktkd*):

- On the back side of the PCB (the side with the NAND chips, near the large Kioxia/package area), look
  near silkscreen **`TP83`** and component **`U14`**.
- `TP63` and `TP65` are **two larger round solder test pads, stacked one above the other**, to the left
  of the `TP83` marking and above `U14` (see the annotated photo in this repo):
  - **TP63 (upper pad)** = speaker **RX** (signal *into* the speaker)
  - **TP65 (lower pad)** = speaker **TX** (signal *out of* the speaker)
- **GND** can be taken from any board ground point (for example USB shield if present, or a verified GND
  test point). **Before** connecting GND, unplug all power and verify with your multimeter's continuity
  mode that your chosen GND point connects to the **outer barrel contact (ground)** of the speaker's
  12 V DC power jack.

If `TP63`/`TP65` are not where expected on your board revision, **stop** — do not guess pads. Compare
with the annotated photo and verify with a multimeter against ground and known UART idle levels.

---

## 5. UART wiring and terminal software

### Electrical settings and wiring

| Parameter | Value |
|---|---|
| Voltage level | **3.3 V TTL** |
| Baud rate | **115200** |
| Data bits | **8** |
| Parity | **None (N)** |
| Stop bits | **1** (i.e. **8N1**) |
| Flow control | **None** (disable RTS/CTS and XON/XOFF) |

Cross TX and RX (adapter TX goes to speaker RX; adapter RX goes to speaker TX):

```text
  USB-to-UART adapter (3.3 V TTL ONLY)          L05G PCB test points
  -----------------------------------          -------------------
      TX  ---------------------------------->   TP63  (speaker RX)

      RX  <----------------------------------   TP65  (speaker TX)

      GND ------------------------------------  GND (verified ground)

      VCC / 3V3 / 5V  ----X  DO NOT CONNECT X----  (leave disconnected!)

  Speaker 12 V barrel jack  <-- powered ONLY by its own original PSU
```

### Serial terminals (pick one)

First identify the port on your PC:
- Linux: `/dev/ttyUSB0` (or `/dev/ttyUSB1`; check `ls /dev/ttyUSB*` or `dmesg | tail -20`). If permission
  is denied, your user may need the `dialout` group (or run with `sudo` for a quick test).
- macOS: `/dev/cu.usbserial-*` or `/dev/cu.SLAB_USBtoUART` (check `ls /dev/cu.*`).
- Windows: `COM3` (etc.) — find it in Device Manager under "Ports (COM & LPT)".

Examples:
- **Linux (`picocom`)**: `picocom -b 115200 --flow n /dev/ttyUSB0`
  (exit picocom with `Ctrl-A` then `Ctrl-X`). For logging: add `--logfile session.log`.
- **Linux/macOS (`tio`)**: `tio -b 115200 /dev/ttyUSB0` (`Ctrl-T` then `Ctrl-Q` exits tio).
- **Linux (`minicom`)**: `sudo minicom -D /dev/ttyUSB0 -b 115200` (disable hardware flow control in
  `Ctrl-A` → `O` → Serial port setup if minicom sets it).
- **Windows (PuTTY)**: Connection type **Serial**; Serial line `COM3` (your port); Speed `115200`;
  Data bits `8`, Stop bits `1`, Parity `None`, Flow control `None`. In Category → Connection → Serial
  confirm "Flow control: None". In Session → Logging enable "All session output" to a file so you keep
  a full log of boot messages and U-Boot commands.

### Using this repository's `serial_console.py` instead

`unlock/serial_console.py` works on Linux, macOS, and Windows via **Python 3 + `pyserial`**:

```sh
python3 -m pip install pyserial
```

Common options (all subcommands accept them after the subcommand name):
- `--port` (required) — serial device or `COMx`
- `--baud` — default `115200`
- `--log FILE` — appends session output to a log file (raw stream, unredacted by default)
- `--redact REGEX` — repeatable regex replaced by `<REDACTED>` in log-file lines (terminal output is
  still shown live; use `--redact` if you plan to share logs and want extra filtering of serials/tokens)
- `--timeout SECONDS` — default per-command timeout (`30`)
- `--char-delay SECONDS` — inter-character delay when sending lines (default `0.005` = 5 ms). Slow
  character pacing matters on U-Boot: blasting a whole command string at 115200 baud can overrun
  U-Boot's UART receive buffer without flow control and drop characters.

Exit codes: `0` success, `1` console/parse error, `2` timeout, `3` safety refusal.

---

## 6. Golden rules before you touch anything

1. **Never run `saveenv` (or `env save`).** Ever. Saving `bootargs` with `rdinit=...` to NAND would force
   every subsequent boot into a shell that never mounts `/system`, starts Android services, or starts
   Wi-Fi — and stock U-Boot's saved environment would then be altered in flash. Our procedures keep
   `bootargs` changes **in RAM only**. `unlock/serial_console.py` **hard-blocks `saveenv` and `env save`
   in code with no override flag**.
2. **Never write or erase NAND from U-Boot in normal procedures.** No `nand write`, `nand erase`,
   `flash`, or `nand scrub`. `serial_console.py` also blocks these by default (they would additionally
   require both an override flag *and* a typed confirmation phrase, and **normal users never need or
   should use that** — documented only so you understand the guard). `run storeboot` is **not** a flash
   write: in Amlogic U-Boot `storeboot` means *"boot from storage (NAND)"* — it loads and starts the
   kernel from flash without erasing or writing flash.
3. **Never flash `mtd0` (`bootloader`), `mtd1`, `mtd3` (`boot`), or `mtd4` (`system`).** The entire
   Hermes approach uses the stock squashfs lower images read-only plus UBIFS overlay files.
4. **Read first, back up second, modify last.** First session on a new speaker: capture boot log,
   `printenv` (in RAM), `mtdparts`, `cat /proc/mtd`, and take backups before changing anything persistent.
5. **Never touch overlayfs `workdir` (`/cache/.system.work`).** Never create, edit, or delete files
   inside `workdir`. Also never edit `/cache/.system.overlay/...` (upperdir) directly while `/system`
   overlayfs is mounted on `/system` (Section 9 explains the two safe contexts).
6. **Never edit `/etc/passwd` or overlay an `etc/passwd`.** See Section 10 — malformed lines cause
   Dropbear `User account 'root' is locked`, and `libc_stubs.so` overrides `getpwnam` anyway.
7. **Never restore another speaker's `mtd6` (`factory`) or raw bootloader dump.** Unit-unique factory
   calibration and MACs belong only to the speaker they came from, and raw NAND+OOB images require
   matching raw write semantics that we deliberately never automate.

---

## 7. Method A — Non-persistent root in RAM (recommended first try, zero flash writes)

**Goal:** obtain a BusyBox `ash` root shell as PID 1 in initramfs RAM without Android `/init` running,
using only RAM-resident U-Boot variables. **Zero writes to NAND flash.** A power cycle undoes everything.

### What the `bootargs` change does and why it works

We append:
```text
rdinit=/sbin/busybox -- ash -s
```
to `bootargs` **in U-Boot RAM only**.

Why this produces a root shell:
- Normally Linux `init/main.c` runs the initramfs program specified by the kernel command-line parameter
  `rdinit=` (default `/init`). Setting `rdinit=/sbin/busybox` tells the kernel to execute
  `/sbin/busybox` **as PID 1** in the initramfs (rootfs) instead of `/init`.
- Because `bootargs` is tokenized by the kernel's command-line parser, the tokens `--`, `ash`, and `-s`
  (which have no `=` of their own after the initcall option) are passed to PID 1 as arguments:
  `busybox -- ash -s`.
- BusyBox's multi-call dispatcher skips a leading `--` and looks up the first remaining argument,
  **`ash`**, as the applet to run. `ash` is BusyBox's POSIX shell; its `-s` option tells it to **read
  commands from standard input**.
- Standard input/output for PID 1 is `/dev/console`, which is attached to the UART specified by the
  stock `console=ttyS...` argument already present in stock `bootargs` (preserved by `${bootargs}`).
  Result: you get a root `ash` shell directly on your serial console, **without Android `init`** ever
  starting.

Because we never run `saveenv`, U-Boot's copy of `bootargs` in NAND flash is unchanged. Power-cycling
the speaker restores normal stock boot immediately.

### Step-by-step (manual serial terminal)

1. Connect GND, adapter TX → TP63, adapter RX → TP65 (speaker unplugged from power during wiring).
2. Open your serial terminal (`picocom -b 115200 /dev/ttyUSB0` or PuTTY, 115200 8N1, no flow control).
3. Plug in the speaker's 12 V PSU. Within the first seconds you should see boot ROM output starting with
   `GXG:BL1...`, followed by `U-Boot 2015.01...` **[HW-VERIFIED]**.
4. Immediately **press Enter (sends CR, `\r`) repeatedly** (several presses per second) to interrupt
   autoboot. When successful, you land at the U-Boot prompt:
   ```text
   axg_s420_v1_gva#
   ```
   *(If Android already booted, just unplug power and try again — or press `Ctrl-C` if a U-Boot command
   is running.)*
5. At `axg_s420_v1_gva#`, inspect environment **before** changing anything:
   ```sh
   printenv bootargs
   printenv loadaddr
   mtdparts
   ```
   Save the `printenv bootargs` output into your log/notes — you may want to compare it later.
   *(On our verified board `loadaddr` resolved to `0x01080000`; verify on yours with `printenv loadaddr`.)*
6. Set RAM-only `bootargs` and verify them:
   ```sh
   setenv bootargs ${bootargs} rdinit=/sbin/busybox -- ash -s
   printenv bootargs
   ```
   Check that the printed `bootargs=` line contains `rdinit=/sbin/busybox -- ash -s`. If it does not,
   **do not boot** — re-run `setenv` or simply power-cycle the speaker (RAM changes are discarded on power loss).
7. Boot the kernel into the ramfs shell:
   ```sh
   run storeboot
   ```
8. After kernel boot messages you should see BusyBox `ash` banner / prompt (often `/ #` or `#`).
   Press Enter once. You are now **root PID 1 shell in RAM** **[HW-VERIFIED technique]**.

### Step-by-step (automated with `serial_console.py enter-ramfs`)

From the repository root on your PC:

```sh
python3 unlock/serial_console.py enter-ramfs \
  --port /dev/ttyUSB0 \
  --log ramfs-boot.log
```

What it does:
- Prints instructions to **power-cycle the speaker now** (unplug and reconnect the 12 V PSU), then sends
  `\r` bursts (`--interrupt-window` / `--interrupt-duration`, default 60 s window) until the U-Boot
  prompt regex (`--uboot-prompt`, default `axg_s420_v1_gva#`) is seen.
- Sends `setenv bootargs ${bootargs} rdinit=/sbin/busybox -- ash -s`, checks echo/errors, then runs
  `printenv bootargs` and **verifies** `rdinit=/sbin/busybox` and `-- ash -s` appear in `bootargs=` output
  before it will touch `run storeboot`.
- Sends `run storeboot`, then probes for the shell with a **non-echoable marker**
  (`V=R<n>Q; echo ${V}END` — the echoed command contains literal `${V}END`, not `R<n>QEND`, so serial
  echo alone can never fake a ready shell). `--shell-prompt` is also configurable.
- Never transmits `saveenv` (hard-blocked in code).

If you already interrupted U-Boot manually and are sitting at `axg_s420_v1_gva#`, add `--already-in-uboot`.

To run a few inspection commands automatically and then drop into an interactive session:

```sh
python3 unlock/serial_console.py enter-ramfs \
  --port /dev/ttyUSB0 \
  --cmd "cat /proc/mtd" \
  --cmd "tr ' ' '\n' < /proc/cmdline | grep ubi" \
  --interactive
```
(Inside `--interactive`, press **`Ctrl-]`** to exit the tool cleanly without hanging.)

### First commands in the ramfs root shell

Set a usable `PATH` and library path and mount pseudo-filesystems only if not already mounted
(commands adapted from the project's proven read-only inspection sequence):

```sh
/sbin/busybox mkdir -p /proc /sys /dev /mnt/sys
/sbin/busybox mount -t proc proc /proc 2>/dev/null
/sbin/busybox mount -t sysfs sysfs /sys 2>/dev/null
/sbin/busybox mount -t devtmpfs devtmpfs /dev 2>/dev/null
export PATH=/sbin:/bin:/system/bin:/system/usr/bin:/usr/bin
export LD_LIBRARY_PATH=/system/lib

id
cat /proc/mtd
cat /proc/mounts
ls -la /sbin/busybox /etc/ld.so.preload /lib/libc_stubs.so /dev/mtd* /dev/ubi* 2>&1
```

Notes:
- Re-mounting `proc`/`sysfs`/`devtmpfs` when already mounted is harmless or prints a busy/already-mounted
  message; ignore such mount messages and verify with `mount` or `cat /proc/mounts`.
- `/etc/ld.so.preload` should list `/lib/libc_stubs.so` — keep it in mind for everything related to users
  and home directories (Section 10).

### Mounting `/system` squashfs read-only in the ramfs shell

On a pure `rdinit` boot, Android `init` has **not** mounted `/system` yet. Mount the `system` squashfs
**read-only** (default path `/system`, or `/mnt/sys` if you prefer not to touch the stock `/system` mountpoint):

```sh
/sbin/busybox mount -t squashfs -o ro /dev/mtdblock4 /system
cat /system/build.prop
ls -l /system/usr/bin/dropbearmulti /system/usr/bin/sshd /system/usr/bin/sshd_keys
cat /system/usr/bin/insert_modules.sh
```
*(Verify `mtd4` is `system` in `/proc/mtd` before using `/dev/mtdblock4`.)*

Note `/system/build.prop` on the raw squashfs still contains `ro.product.release.track=stable-channel`
on stock firmware — that is expected and normal (see Section 9 and Section 10.5 about how Dropbear reads
properties via Android's property store, **not** by reading `build.prop` from disk).

### Attaching and mounting `mtd7` UBIFS (`/data` and `/cache` storage) from ramfs

Read carefully — getting UBI device nodes right is the most common place people make mistakes.

**UBIFS safety rules:**
- **Never mount the `data` UBIFS volume read-write a second time while Android is running and already
  using it.** Mounting a live UBIFS filesystem twice concurrently **will corrupt it**.
- Only mount `mtd7` UBIFS from a ramfs shell **before Android `/init` has started** (pure `rdinit` boot).
- Prefer **`-o ro`** for read-only inspection. If you intentionally edit upper files offline (Method B),
  mount read-write **once**, make your edits, run `sync`, **unmount cleanly (`umount`)**, and **detach
  UBI (`ubidetach`)** if you attached it manually — before running `exec /init` or rebooting.

Step by step:

```sh
tr ' ' '\n' < /proc/cmdline | grep ubi
ls -l /dev/ubi* 2>&1
cat /proc/mounts
```

*(We filter `cmdline` for `ubi` on purpose: raw `/proc/cmdline` on Xiaomi firmware also contains your `didkey` device token — avoid printing, logging with `--log` without `--redact 'didkey=[^ ]+'`, or posting raw `cmdline` publicly.)*

1. **Is UBI on `mtd7` already attached by the kernel?**
   - Stock `bootargs` may contain `ubi.mtd=7`. When the kernel sees `ubi.mtd=7` in `bootargs`, the kernel's
     UBI subsystem attaches `mtd7` itself during boot — **even with `rdinit`**, because kernel bootarg
     handling happens before PID 1 runs. In that case `/dev/ubi7_0` (UBI device number **7**, volume 0)
     already exists, and running `ubiattach` again for mtd7 will print an "already attached" / `EBUSY`
     error (harmless — do not force it, just use the existing `/dev/ubi7_0`).
   - If `/dev/ubi7_0` does not exist and `ls /dev/ubi*` shows no attached device (only `ubi_ctrl`), attach
     it manually (both `/sbin/ubiattach` and `ubiattach` were observed locations; try `/sbin/ubiattach`):
     ```sh
     /sbin/ubiattach /dev/ubi_ctrl -m 7
     ls -l /dev/ubi*
     ```
     When attached **manually** without `-d 7`, `ubiattach` picks the **lowest free UBI device number**,
     which is normally **0**, creating **`/dev/ubi0_0`** (not `/dev/ubi7_0`!) for volume 0. This exact
     difference (`/dev/ubi7_0` on normal boot vs `/dev/ubi0_0` after manual `ubiattach`) was seen on the
     project unit — so **always check `ls /dev/ubi*` and use the node that actually appeared**.
2. **Mount UBIFS on `/cache` (so offline paths match normal-boot names)**:
   ```sh
   /sbin/busybox mkdir -p /cache
   # Use the volume node that actually exists (/dev/ubi7_0 OR /dev/ubi0_0), e.g.:
   /sbin/busybox mount -t ubifs -o ro /dev/ubi7_0 /cache
   # (replace /dev/ubi7_0 with /dev/ubi0_0 if that is the volume node you saw)
   /sbin/busybox mount
   ```
   *(If mounting reports an invalid node name, run `ls -l /dev/ubi*` and mount the `ubiX_0` character
   device that corresponds to mtd7 — `ubinfo`/`ubinfo -a` or `cat /proc/mtd` help cross-check if present.)*

Once mounted on `/cache` (whether via `/dev/ubi7_0` or `/dev/ubi0_0`), check what is inside:

```sh
ls -la /cache
ls -la /cache/.system.overlay
ls -la /cache/.data
```
- `/cache/.system.overlay` = upperdir of `/system` overlay (`upperdir` of `upperdir=/cache/.system.overlay`
  on normal boot).
- `/cache/.data` = directory whose contents are `/data` on normal boot (`/cache/.data/ssh` ↔ `/data/ssh`).
  **Confirm this correspondence on your unit** (e.g. compare directory names/known files) before writing.

To cleanly detach after read-only inspection before running Android `init` (`exec /init`) or rebooting:

```sh
sync
umount /cache
umount /system
# Only if you attached it manually (or as in the project's cleanup sequence, which then execs /init):
ubidetach /dev/ubi_ctrl -m 7
```
If `ubidetach` reports it is not attached, that is fine. Unmounting and detaching lets stock `/init`
attach and mount `/system`, `/cache`, and `/data` cleanly on its own (the project's proven cleanup did
`umount` + `ubidetach` before `exec /init`).

### Returning to stock Android

- **Simplest:** unplug the speaker's 12 V power, wait 5 seconds, plug it back in. Because you never ran
  `saveenv`, U-Boot loads stock `bootargs` from flash and boots Android normally. (Cleanly `umount` and
  `ubidetach` first if you mounted UBIFS read-write and want maximum cleanliness, or just `sync` and power-cycle.)
- **Without power-cycling:** if you mounted `/system` or `/cache` manually, unmount them and `ubidetach`
  first, then run:
  ```sh
  exec /init
  ```
  `exec /init` replaces PID 1 BusyBox `ash` with stock Android `/init`, which mounts filesystems, starts
  services, and brings up Wi-Fi.

### Networking and temporary shells in Method A — what works and what to expect

In a **pure `rdinit` ramfs shell**, Wi-Fi drivers and `wpa_supplicant` have **not** been started by Android
`init` (although kernel modules exist in `/system/lib/modules` and `/system/usr/bin/insert_modules.sh`
loads them). You therefore have two practical ways to get network access or run Dropbear without
permanently changing anything:

#### Option A1 — Proven RAM-only temporary `telnetd` + `exec /init` (project's bootstrap method) [HW-VERIFIED technique]

This is the exact technique the project used for temporary root network access before SSH was hardened
(adapted from the proven sequence: run BusyBox `telnetd` on port 2323 with `/bin/sh`, then `exec /init`).

> **CRITICAL SECURITY WARNING — READ BEFORE STARTING `telnetd`:**
> `telnetd -p 2323 -l /bin/sh` starts an **unencrypted, passwordless root shell on TCP port 2323** for
> **anyone on your network**. This speaker has **no `iptables`** on the stock setup, so you cannot
> restrict clients by IP with a simple firewall rule.
> - Only do this on a **private, trusted LAN** (never on shared/public Wi-Fi).
> - Keep it running for **minutes, not days**.
> - **Immediately stop it** (`killall telnetd` — verify `ps | grep telnetd` is gone) as soon as you have
>   secured SSH or finished temporary network transfers.

Commands at the **ramfs root shell**:

```sh
/sbin/busybox mkdir -p /proc /sys /dev
/sbin/busybox mount -t proc proc /proc 2>/dev/null
/sbin/busybox mount -t sysfs sysfs /sys 2>/dev/null
/sbin/busybox mount -t devtmpfs devtmpfs /dev 2>/dev/null

# Make sure /system and UBIFS mounts you created are cleanly unmounted/detached
# before stock /init mounts them itself:
umount /cache 2>/dev/null
umount /system 2>/dev/null
ubidetach /dev/ubi_ctrl -m 7 2>/dev/null

/sbin/busybox telnetd -p 2323 -l /bin/sh
echo TEMP_TELNET_READY
exec /init
```

- `telnetd` daemonizes into RAM. `exec /init` then replaces PID 1 with stock Android `init` — stock Wi-Fi
  comes up normally (typically 30–60 s), and `telnetd` keeps running on RAM rootfs `/`.
- From your PC on the same LAN, connect to port 2323 (use `<SPEAKER_IP>` — find its DHCP IP from your
  router's client list or your network's ARP table):
  - Linux/macOS: `telnet <SPEAKER_IP> 2323` (if `telnet` is installed)
  - Windows: PuTTY → connection type **Telnet** → host `<SPEAKER_IP>` → port `2323`
- You get a root `/bin/sh` prompt without any login.
- **When finished, from that shell (or over SSH later) run:**
  ```sh
  killall telnetd
  ps | grep telnetd
  ```
  Confirm no `telnetd` process remains. Remember `telnetd` was started from RAM and is **not** in any
  startup script, so it also disappears on the next reboot — but do not rely on rebooting when you can
  `killall telnetd` immediately.

#### Option A2 — Temporary key-only Dropbear started in pure ramfs BEFORE `exec /init`

**Status:** property-gate bypass verified **[QEMU-VERIFIED]** (empty property workspace lets the
`stable-channel` check pass); full sequence of keeping this Dropbear process running across `exec /init`
while Wi-Fi comes up is **[REASONED — verify on your unit]** based on Dropbear daemonizing before `init`
runs and binding `0.0.0.0` (wildcard address, which does not require `wlan0` to have an IP at bind time).

Why it can work: Dropbear checks `ro.product.release.track` **once at process startup** (Section 10.5),
and checks it through Android's shared property store (`libglibc_bridge.so`), which is empty/uninitialized
when started in pure `rdinit` **before** `/init` populates it. If Dropbear starts then (daemonizing and
binding `0.0.0.0:2222`), and you subsequently run `exec /init`, the already-running Dropbear process keeps
its listening socket while `init` brings up Wi-Fi.

Steps at the **pure `rdinit` ramfs shell** (before `/init` has ever run in this boot):

```sh
/sbin/busybox mkdir -p /proc /sys /dev /system /etc/dropbear /.ssh
/sbin/busybox mount -t proc proc /proc 2>/dev/null
/sbin/busybox mount -t sysfs sysfs /sys 2>/dev/null
/sbin/busybox mount -t devtmpfs devtmpfs /dev 2>/dev/null
/sbin/busybox mount -t squashfs -o ro /dev/mtdblock4 /system
export LD_LIBRARY_PATH=/system/lib
export PATH=/sbin:/bin:/system/bin:/system/usr/bin
```

1. Install your **ECDSA public key** (one line) into `/.ssh/authorized_keys` directly via UART
   (no network or `scp` needed — `cat` with Ctrl-D reads pasted text from serial):
   ```sh
   chmod 700 /.ssh
   cat > /.ssh/authorized_keys
   # Now paste your single 'ecdsa-sha2-nistp256 AAAA... comment' line, press Enter, then press Ctrl-D.
   chmod 600 /.ssh/authorized_keys
   cat /.ssh/authorized_keys
   ```
2. Ensure a host key exists at `/etc/dropbear/dropbear_ecdsa_host_key`:
   - On-speaker generation using the `sshd_keys` alias (verified in QEMU with the real binary):
     ```sh
     /system/usr/bin/sshd_keys -t ecdsa -s 256 -f /etc/dropbear/dropbear_ecdsa_host_key
     chmod 600 /etc/dropbear/dropbear_ecdsa_host_key
     ```
   - Or, if `sshd_keys` cannot run due to ramfs library paths, generate on your PC with
     `dropbearkey -t ecdsa -s 256 -f hostkey` (from Debian/Ubuntu package `dropbear-bin`), base64-encode it
     on PC (`base64 -w0 hostkey`), and decode on the speaker to `/etc/dropbear/dropbear_ecdsa_host_key`
     using `/system/bin/base64 -d` (paste the base64 line then Ctrl-D with `cat` into a temp file, decode,
     verify size > 0, and `chmod 600`). Never share private host keys.
3. Start Dropbear in daemon mode with `-s` (password logins disabled), logging to RAM `/tmp/dropbear.log`:
   ```sh
   mkdir -p /etc/dropbear /tmp
   /system/usr/bin/sshd -R -r /etc/dropbear/dropbear_ecdsa_host_key -s -p 2222 -E >> /tmp/dropbear.log 2>&1
   ```
   **Immediately check the log and process before continuing:**
   ```sh
   cat /tmp/dropbear.log
   ps | grep sshd
   ```
   - If you see **`disabled on stable-channel`**, the property store was already initialized on your unit
     and Dropbear exited. Do not proceed with Option A2 — use Option A1 or Method B instead.
   - If you see host-key errors (`Couldn't read or generate hostkey`, `Couldn't create new file`),
     verify `/etc/dropbear` exists and `/etc/dropbear/dropbear_ecdsa_host_key` is non-empty and `0600`.
4. Cleanly unmount your manual `/system` squashfs mount so Android `init` can mount `/system` normally
   (if `umount /system` says **busy** because `sshd` still has a library mapped from it, leave `/system`
   alone or reboot and use Option A1 — do **not** force-unmount):
   ```sh
   umount /system 2>/dev/null || echo "system busy (sshd libs mapped) - leave mounted at /system or use Option A1"
   exec /init
   ```
   *(Note: if `/system` remains mounted from squashfs at the same mountpoint, Android `init`'s own mount
   commands may report already-mounted or mount over it; behavior here is part of the hardware-unverified
   caveat above. Method B avoids all of this fragility.)*

5. Once Wi-Fi has connected (~30–60 s), test key login from PC:
   ```sh
   ssh -i ~/.ssh/l05g_ecdsa -o IdentitiesOnly=yes -o PreferredAuthentications=publickey \
       -o BatchMode=yes -p 2222 root@<SPEAKER_IP> id
   ```
   Everything in Option A2 lives in RAM (`/.ssh`, `/etc/dropbear`) and disappears on power cycle — **zero
   flash writes**. Note `/data` and `/cache` were not mounted by `sshd` in this setup; if you also want to
   run `backup_partitions.py` or `harden_ssh.sh` over that SSH session, you will be able to mount/read
   filesystems once Android `init` has brought them up — **never mount `mtd7` UBIFS rw a second time**
   if Android `init` already mounted it (inspect `/proc/mounts` first!).

---

## 8. Getting backups off the speaker

**Back up before making any persistent (Method B) changes.** We recommend two complementary backups:

1. **Linux data-area MTD backups (`mtd0`–`mtd7`) over SSH** using `unlock/backup_partitions.py` —
   clean, automated, size-checked, SHA-256 + device-side checksum verified, with `manifest.json`.
   Requires working SSH on the speaker (e.g. via Method B SSH or Option A2 SSH above).
2. **Bit-accurate raw `mtd0` (`bootloader`) dump including OOB/spare and bad-block markers from U-Boot**
   using `nand read.raw` + `unlock/serial_console.py md-dump` — works with **nothing but UART**, before
   any OS or SSH exists, and is the gold-standard copy of the bootloader area.

Also know how to do a manual raw MTD pull over `telnet` + `nc` if you are in the temporary telnet state.

### 8.1 Linux `/dev/mtdN` reads vs U-Boot raw NAND (`read.raw`) — what is the difference?

This distinction matters, so read it carefully:

- **Linux MTD device nodes (`/dev/mtdN` char device, `/dev/mtdblockN` block device)** expose the linear
  **data area** of an MTD partition through the Linux MTD subsystem:
  - **OOB / spare bytes** (ECC area, bad-block markers, filesystem-specific metadata stored in spare)
    are **not included**. On this board pages are 2 KiB (`2048` B) with 64 B OOB (`2112` B raw stride),
    so OOB makes up a significant part of a raw dump.
  - Bad-block handling / read behavior through MTD depends on the kernel driver (`mtd_read` returns data
    area bytes without OOB; factory bad blocks on a partition can affect exact byte-stream reads).
  - For `mtd7` (`data`), reading the raw MTD device dumps physical eraseblocks including **UBI headers
    and erase-counter blocks**, not a tidy logical filesystem tree — UBIFS also stores compressed data
    and moves logical blocks around for wear leveling. And if `mtd7` is mounted while you read it, the
    result is **crash-consistent** (like a power loss), not a clean application-consistent snapshot.
  - On the project unit, a plain Linux MTD read of `mtd0` also produced only a **partial logical read**
    compared with the full U-Boot raw dump — another reason we insist on a U-Boot raw `mtd0` backup.
- **U-Boot `nand read.raw` reads raw physical pages including OOB/spare and bad-block markers** into
  RAM. That is the only way here to capture a bit-accurate archival image of the bootloader region.

**Conclusion:** do both. Linux MTD dumps are great for `mtd2`–`mtd7` reference images and verifying what
Linux sees; U-Boot `read.raw` is essential for `mtd0` bootloader archival. And **never restore a raw+OOB
image with plain `nand write`** (OOB placement and ECC would be wrong — raw restore requires `write.raw`
and matching geometry; this repository deliberately never automates NAND writes).

### 8.2 Automated Linux MTD backups over SSH — `backup_partitions.py`

`unlock/backup_partitions.py` runs on **your PC** (Linux/macOS/Windows with Python 3 and an OpenSSH
`ssh` client in `PATH`).

Why it streams `dd` binary stdout over `ssh` instead of `scp`/`sftp`:
- The speaker's Dropbear 2016.74 has **no `sftp-server`** (`sftp` fails immediately).
- Modern OpenSSH (OpenSSH 9.0+) uses **SFTP by default** for `scp`, so plain `scp` to the speaker fails
  unless you force legacy SCP protocol with `-O`.
- Streaming `dd if=...` binary stdout over `ssh` needs **no SFTP server and no remote shell file
  writes** — nothing is ever written to the speaker's flash during the backup. It also avoids loading
  everything through intermediate files on the speaker's small ramfs.

What `backup_partitions.py` does on each selected partition:
1. Runs `cat /proc/mtd` over SSH and parses real sizes/names (the device's `/proc/mtd` is authoritative;
   warns if it differs from the reference `OPENMASTER.1.52.40` table).
2. Validates `--partitions` tokens against the live `/proc/mtd` list (accepts `0`, `mtd0`, `boot`, `system`
   etc., comma-separated, or `all`).
3. Refuses to overwrite existing `.bin`/`manifest.json` files unless `--force` is passed — **checked
   before any partition data is transferred**.
4. Runs `sync` before reading live `mtd7` (`data`).
5. Streams `dd if=/dev/mtdN bs=65536 status=none 2>/dev/null` over `ssh` (auto-falls back to BusyBox
   `/sbin/busybox dd` and omits `status=none` if unsupported; **stderr is redirected to `/dev/null` on
   the speaker** so `dd` progress records never corrupt binary stdout). With `--no-raw` it uses
   `/dev/mtdblockN` instead of `/dev/mtdN` — both are still Linux data-area reads without OOB (the flag
   name refers only to avoiding character-MTD linear reads; raw OOB dumps require U-Boot `read.raw`).
6. Writes to `<name>.part` first, verifies exact byte count equals `/proc/mtd` size, computes local
   **SHA-256**, and optionally compares a device-side checksum (`--checksum auto` detects `sha256sum`
   then `md5sum`, standalone or `/sbin/busybox`; `sha256`, `md5`, or `none` also accepted). Local SHA-256
   is always computed and stored in `manifest.json`.
7. Only after size and checksum pass does it atomically rename `.part` to `mtd<N>-<name>.bin`. On
   checksum or size mismatch it exits non-zero, keeps `.part` for inspection, and marks
   `"complete": false` in `manifest.json` — never presenting a bad file as a finished backup.
8. Writes `manifest.json` and `SHA256SUMS.txt` including timestamp, device model/build (`getprop`
   read-only), partition sizes, SHA-256 digests, and verification status. It never fetches `/proc/cmdline`
   or `build.prop` into your backup folder specifically to avoid unnecessarily writing token-bearing
   metadata into loose text files.

Built-in safety: `SshRunner` passes list arguments to `subprocess.run` (never `shell=True`), rejects
`--host`/`--user` values that look like SSH options (`-...`), builds remote commands only from fixed
templates plus validated integer MTD indices, and has an internal read-only audit guard refusing any
command containing `of=`, `nand write`, `saveenv`, `mkfs`, etc. Unit tests run it against a fake `ssh`
binary on `PATH` and assert that zero write/flash commands are ever sent.

**Usage (put `--out` OUTSIDE any git repository!):**

```sh
# All partitions (mtd0..mtd7 as reported by /proc/mtd), key-only hardened SSH on port 2222:
python3 unlock/backup_partitions.py \
  --host <SPEAKER_IP> \
  --port 2222 \
  --identity ~/.ssh/l05g_ecdsa \
  --out "$HOME/l05g-private-backups/2026-12-28-full"

# Subset selection by index or name:
python3 unlock/backup_partitions.py \
  --host <SPEAKER_IP> \
  --identity ~/.ssh/l05g_ecdsa \
  --partitions boot,system,recovery \
  --out "$HOME/l05g-private-backups/boot-system-recovery"

# If you are still on temporary blank-password (-B) SSH during bootstrap (unsafe on untrusted LAN!):
# Note BatchMode=yes still permits 'none' auth against a -B server, so it works — only on a trusted LAN.
python3 unlock/backup_partitions.py \
  --host <SPEAKER_IP> \
  --partitions 0,2,3 \
  --out "$HOME/l05g-private-backups/first-pass"
```

If you rooted **over Wi-Fi** with `unlock/wifi/l05g_root.py` (see [`UNLOCKING-WIFI.md`](UNLOCKING-WIFI.md)),
key-only ECDSA Dropbear is already running on port `2222` — pass `--identity ~/.local/share/l05g-root/id_ecdsa`
(or your custom `--key`) and `--port 2222` right away; `harden_ssh.sh` is optional because Wi-Fi root already
installs `-s` and never `-B`.

`--host` can also come from env `HERMES_SSH_HOST`. `--identity` is optional; omit it if your key is in
`ssh-agent` or SSH config (`unlock/ssh_config.example`). Other options: `--user` (default `root`),
`--port` (default `2222`), `--checksum {auto,sha256,md5,none}`, `--known-hosts FILE`, `--force`,
`--timeout SECONDS` (per-partition transfer timeout, default 600), `--no-raw` (use `/dev/mtdblockN`),
`--ssh-opt OPT` (repeatable extra `-o` option for `ssh`).

Verify stored checksums later:
```sh
cd "$HOME/l05g-private-backups/2026-12-28-full"
sha256sum -c SHA256SUMS.txt
# On macOS: shasum -a 256 -c SHA256SUMS.txt
```

### 8.3 Bit-accurate raw `mtd0` backup from U-Boot (`nand read.raw` + `md-dump`)

This method uses **only UART and U-Boot** — you do not even need the kernel to boot.

#### Verified addresses, sizes, and what worked on this board

From the project's proven raw `mtd0` dump workflow (which produced `mtd0-bootloader-raw-oob.bin` of
exactly **2,162,688 bytes** with matching CRC32 before/after):

- U-Boot prompt: `axg_s420_v1_gva#`
- `loadaddr` on this board: **`0x01080000`** (used via `${loadaddr}` in `nand read.raw` and as explicit
  base `0x01080000` in the CRC32/`md.b` chunk map).
- NAND selection: `nand device 0`
- Raw read command:
  ```sh
  nand read.raw ${loadaddr} 0x00000000 0x400
  ```
  - Third argument `0x400` is **1024 pages** (2 MiB ÷ 2 KiB/page = 1024 = `0x400` pages — `mtd0` size is
    `0x200000` = 2 MiB).
  - U-Boot's `read.raw` places raw page data (2048 B data + 64 B OOB = 2112 B per page on this 2 KiB-page
    NAND) into RAM, so 1024 pages occupy:
    - Data: `1024 × 2048 = 2,097,152` B (`0x200000`)
    - OOB: `1024 × 64 = 65,536` B (`0x10000`)
    - **Total RAM footprint: `0x210000` = 2,162,688 bytes** (`crc32 ${loadaddr} 0x00210000` checks it).
  - Always run `nand info` and `help nand` on your unit to confirm page/OOB geometry before assuming
    `2112` B page stride on a different NAND flash part.
- Chunking:
  - The project first tried a single `md.b ${loadaddr} 0x00200000` (data-only 2 MiB) and also tested raw
    reads with `crc32` + `md.b`. A single 2 MiB `md.b` produces ~12 MB of ASCII text over 115200 baud —
    about **15–20 minutes** per full pass — and a single dropped byte or corrupted character silently
    shifts data if you do not verify checksums.
  - The **proven reliable** approach chunked RAM into **`0x10000` (65,536-byte / 64 KiB)** blocks:
    - total `32` chunks of `0x10000` cover the `0x200000` (2 MiB) data area, plus a 33rd chunk of
      `0x10000` covering `0x200000` to `0x210000` (the OOB area) → **`0x210000` total = 33 chunks of
      `0x10000`** (`0x210000 / 0x10000 = 33` exact chunks). Using only 32 chunks would stop at
      `0x200000` and omit the entire 64 KiB OOB area. Always compute chunks from exact total size
      `0x210000`.
    - For each chunk at RAM address `0x01080000 + offset`:
      1. Run U-Boot `crc32 <addr> 0x10000` (except final partial size if different — here every chunk is
         exact `0x10000`), which prints `... ==> <8 hex digits>`.
      2. Run U-Boot `md.b <addr> 0x10000` (byte display, **16 bytes per line**).
      3. On PC, parse the hex lines, verify exact byte count and contiguous addresses, and compare local
         CRC32 (`zlib.crc32`) against U-Boot's CRC32. Retry the chunk up to 5 times on mismatch.
    - Before any chunks: record whole-buffer `crc32 ${loadaddr} 0x210000` (`whole1`).
    - After all chunks: re-run `nand read.raw ${loadaddr} 0x00000000 0x400` from NAND and compute
      `crc32 ${loadaddr} 0x210000` (`whole2`); **verify `whole1 == whole2`** to prove RAM/NAND contents
      did not change or drift during the ~10–20 minute transfer.

`unlock/serial_console.py md-dump` implements this exact verified chunked workflow in clean Python.

#### Running `md-dump` for full raw `mtd0` with OOB

1. Connect UART and power on speaker; interrupt U-Boot into `axg_s420_v1_gva#` (or let `md-dump` send
   `Ctrl-C` and confirm prompt — do this when you are at U-Boot; do not run `md-dump` inside Linux).
2. First, verify in U-Boot manually (one-time check):
   ```sh
   printenv loadaddr
   bdinfo
   nand info
   nand device 0
   ```
   Confirm `loadaddr` is `0x01080000` (if different on your unit, pass `--start <your loadaddr>` and use
   a matching numeric RAM address in `--load-cmd`).
3. Run from your PC (store output **outside** the repo and keep it private):

   ```sh
   python3 unlock/serial_console.py md-dump \
     --port /dev/ttyUSB0 \
     --log uboot-mtd0-raw-session.log \
     --out "$HOME/l05g-private-backups/mtd0-bootloader-raw-oob.bin" \
     --start 0x01080000 \
     --size 0x210000 \
     --chunk-size 0x10000 \
     --format md.b \
     --load-cmd "nand device 0" \
     --load-cmd "nand read.raw \${loadaddr} 0x00000000 0x400" \
     --retries 5 \
     --force
   ```

   Important details about the command above:
   - Shell quoting of `\${loadaddr}` (or single quotes `'nand read.raw ${loadaddr} 0x00000000 0x400'`) is
     intentional: **U-Boot must see literal `${loadaddr}`** so U-Boot itself expands the variable.
     Single quotes in POSIX shells are even clearer:
     ```sh
     --load-cmd 'nand read.raw ${loadaddr} 0x00000000 0x400'
     ```
   - `--start` is the **RAM address** where U-Boot `read.raw` places data (`0x01080000` = `loadaddr`).
     `md-dump` does its own arithmetic `addr = start + offset` for each chunk's `crc32` and `md.b`.
   - `--size 0x210000` is **exact raw byte count in RAM** (`2162688` bytes including OOB). For a
     **2 MiB data-only** dump instead (no OOB), use `--size 0x200000` (2097152 B) and
     `--load-cmd 'nand read ${loadaddr} 0x00000000 0x00200000'` — remember that one is data-area only,
     not a raw OOB backup.
   - `md-dump` enforces:
     - `saveenv` is **always hard-blocked** (cannot be in `--load-cmd`).
     - `nand write`, `nand erase`, `flash` are blocked (never pass them; normal users never need
       `--allow-dangerous-nand-write`).
     - Whole-buffer `crc32` before and after dump (with a re-run of `--load-cmd` in between) must match
       (disable only with `--no-whole-crc` for diagnostics, never for archival backups).
     - Output is written to `.part` chunk-by-chunk and renamed to `--out` only after all chunks and the
       whole-buffer CRC check pass. Refuses overwriting an existing `--out` without `--force`.
     - Writes `<out>.meta.json` with size, format, CRC32 before/after, `whole_crc_match`, file CRC32, and
       SHA-256.

Expect a full `0x210000` raw dump with retries and double whole-buffer CRC passes to take **roughly
15–25 minutes** at 115200 baud (a single `md.b` alone is ~15–20 minutes; per-chunk verification adds
CRC32 commands and one extra whole read). Keep the speaker on its PSU undisturbed and do not close the
terminal.

Afterwards, verify size and record hashes on two independent runs:
- File size for raw `mtd0` should be exactly **2,162,688 bytes** (`stat -c %s file` on Linux, `stat -f %z`
  on macOS, or PowerShell `(Get-Item file).Length`).
- Compare SHA-256 hashes between two separate full dumps (bad-block markers/factory OOB bytes are static
  on healthy flash, so hashes should match). Keep both hashes in your offline backup notes.

### 8.4 Alternative: quick manual MTD dump over temporary `telnet` + `nc`

If you are in the Option A1 temporary `telnetd` state (Android booted via `exec /init`) and do not have
Dropbear running yet, the project used this proven `cat`/`dd` + BusyBox `nc` method for its very first
backup (`mtd0`–`mtd7`). **Security warning:** like telnet, raw `nc` streams are unencrypted on your LAN,
and the telnet shell itself is unauthenticated root — use only on a trusted LAN and stop `telnetd` after.

On the **speaker** (via `telnet <SPEAKER_IP> 2323`), to send `mtd3` (`boot`, 12 MiB) once on TCP port `9103`:
```sh
/sbin/busybox cat /dev/mtd/mtd3 | /sbin/busybox nc -l -p 9103
```
*(Reference notes showed MTD char nodes under `/dev/mtd/mtdN` on the speaker's initramfs device layout;
check `ls -l /dev/mtd*` on your unit — if nodes are `/dev/mtd0` instead, use `/dev/mtd0`. Both are MTD
character device nodes; do not use a non-existent path.)*

Immediately on your **PC** (while speaker `nc` is listening):
```sh
nc <SPEAKER_IP> 9103 > mtd3-boot.bin
```
Repeat with a fresh port per partition (the reference used base port `9100 + N`), run `sync` on the
speaker before reading `mtd7`, check byte sizes against `/proc/mtd`, and compute SHA-256. Prefer
`backup_partitions.py` once SSH is up because it verifies sizes and checksums automatically.

### 8.5 Storing backups safely

- Keep at least **two offline copies** (e.g. two encrypted external drives).
- Store `manifest.json`, `SHA256SUMS.txt`, `.meta.json` files, U-Boot `printenv` text output, and your
  UART logs alongside the `.bin` files (all inside your **private, offline** backup folder, outside Git).
- Check SHA-256 sums again after copying backups to another drive (`sha256sum -c SHA256SUMS.txt`).
- **Never** commit backup `.bin` files to this repository (even `.gitignore` mistakes or force-adds happen).

---

## 9. Method B — Persistent root + SSH via the `/system` overlay

**Goal:** on every normal boot into stock Android `init`, have SSH running on port 2222 with **key-only**
authentication, and pass Dropbear's `stable-channel` gate — **without modifying any squashfs image or
writing to NAND partitions**.

**How it works:**
- Squashfs on `mtd4` (`/system`) is mounted read-only by stock `init`, with an **overlayfs** on top whose
  persistent `upperdir` is `/cache/.system.overlay` on UBIFS (`mtd7`).
- Android `init` reads `/system/build.prop` at boot through the merged overlay view. If we place a
  filtered copy of `build.prop` (with the line `ro.product.release.track=stable-channel` **removed**)
  into the overlay, `init` loads a property store that **never contains `stable-channel`**, so stock
  Dropbear's property check passes on normal boot **[HW-VERIFIED — this is exactly what the project used]**.
  As belt-and-suspenders, our `start_ssh.sh` (both the offline snippet below and `harden_ssh.sh`) also runs
  **`unset ANDROID_PROPERTY_WORKSPACE`** right before launching `sshd`, so `property_get` for `sshd` sees an
  empty property store even if `stable-channel` is still present in Android's shared workspace **[QEMU-VERIFIED]**.
- Appending `sh /data/ssh/start_ssh.sh &` to `/system/usr/bin/insert_modules.sh` (through the overlay or
  its upper file when offline) starts our hardened Dropbear script `/data/ssh/start_ssh.sh` (stored on
  persistent UBIFS `/data`) on every boot.

> **Risks of Method B (read before applying):**
> - It is a **persistent** change to `/system` overlay files (upper files live in `/cache/.system.overlay`
>   on UBIFS `mtd7`). It survives power cycles.
> - **OTA updates can break or revert it.** An OTA can rewrite system files, change `build.prop`, wipe
>   or alter overlays, change partition layouts/offsets, or update `dropbearmulti`. Avoid OTA updates once
>   rooted, and take fresh backups before any update (Section 13).
> - A malformed overlay `build.prop` or syntax error in overlay `insert_modules.sh` can break normal
>   boot services or prevent your SSH from starting. Keep UART attached while testing for the first time
>   so you can watch boot logs — recovery from a bad overlay is straightforward (Section 14).
> - Never flash `mtd0`/`bootloader` and never run `saveenv` in Method B.

### Exact upper paths (and common path confusion explained)

On normal boot, `build.prop` lives at **`/system/build.prop`** (from squashfs root `/build.prop` mounted
at `/system` — not `/etc/build.prop`). Therefore its overlay `upperdir` file is:

| Logical file on running Android | Merged overlay path | Offline `upperdir` path (when UBIFS mounted on `/cache` in ramfs) |
|---|---|---|
| Build properties | `/system/build.prop` | `/cache/.system.overlay/build.prop` |
| Module/service startup script | `/system/usr/bin/insert_modules.sh` (and `/usr/bin/insert_modules.sh` when `/usr` resolves to `/system/usr`) | `/cache/.system.overlay/usr/bin/insert_modules.sh` |
| SSH startup script (persistent UBIFS, not overlay) | `/data/ssh/start_ssh.sh` | `/cache/.data/ssh/start_ssh.sh` |
| ECDSA host key (persistent UBIFS) | `/data/ssh/dropbear_ecdsa_host_key` | `/cache/.data/ssh/dropbear_ecdsa_host_key` |
| Persistent `authorized_keys` | `/data/ssh/authorized_keys` | `/cache/.data/ssh/authorized_keys` |
| Backup of original `insert_modules.sh` | `/data/ssh/insert_modules.sh.original` | `/cache/.data/ssh/insert_modules.sh.original` |

Key points:
- **`/cache/.system.overlay/build.prop`**, **not** `/cache/.system.overlay/etc/build.prop` — `build.prop`
  is directly in the `/system` root.
- `/etc/passwd` is in **rootfs initramfs ramfs** (`/etc`), **not** in `/system` overlay — putting files in
  `/cache/.system.overlay/etc/...` does **not** replace `/etc/passwd` on rootfs! Leave `/etc/passwd` alone
  completely.
- Verify `/usr` resolution on your own device before editing `/usr/bin/insert_modules.sh`:
  ```sh
  readlink -f /usr/bin/insert_modules.sh
  cat /proc/mounts | grep -E "system|usr|cache|ubi"
  ls -l /system/usr/bin/insert_modules.sh /usr/bin/insert_modules.sh
  ```
  On our verified unit both `/usr/bin/insert_modules.sh` and `/system/usr/bin/insert_modules.sh` showed
  the Hermes hook lines and `/system/usr/bin/insert_modules.sh` is the canonical path inside `/system`.
  Editing the merged `/system/usr/bin/insert_modules.sh` (or its resolved path confirmed to be on the
  overlay) is the safest way to ensure you are writing the overlay and **not** a rootfs ramfs file.

### Golden overlayfs rules: two safe write contexts

The lead agent's verified overlay guidance applies in two distinct contexts — pick the one matching how
you booted and **never mix them**:

1. **`workdir` is sacred:** never edit, create, or delete anything inside `/cache/.system.work`
   (`workdir` of `/system` overlay). Overlayfs uses it internally for atomic copy-up/rename operations;
   manual interference breaks overlay state.
2. **Context 1 — Booted normally into Android (overlay mounted on `/system`):**
   - Edit **through the merged `/system` paths** (`/system/build.prop`,
     `/system/usr/bin/insert_modules.sh` or confirmed overlay-resolved `/usr/bin/insert_modules.sh`).
   - Writing a path in the merged mount makes VFS/overlayfs **copy up** the lower file from squashfs into
     `upperdir` (`/cache/.system.overlay/...`) automatically and persist your changes there.
   - Do **not** write directly into `/cache/.system.overlay/...` while `/system` overlayfs is mounted on
     top of it (kernel page caches and upper inode metadata can become stale or inconsistent).
   - Prefer writing to a temp file and then using **`cat tmp > target`** (or appending with `>>`) so you
     **update the file content in place** rather than replacing the inode with `mv` (which can break
     symlinks, hardlinks, or bind mounts). `harden_ssh.sh` does `cat tmp > target` for exactly this reason.
3. **Context 2 — Booted into initramfs/ramfs (`rdinit`) with `mtd7` UBIFS mounted on `/cache` and `/system`
   overlay NOT mounted:**
   - `/system` overlayfs is **not mounted** in this state, so editing **upper files directly** under
     `/cache/.system.overlay/...` is safe and direct (Context 2 offline editing).
   - Verify `/system` overlay is not mounted first: run `grep -E " /system " /proc/mounts` — it should
     print nothing (or only a plain squashfs mount if you mounted squashfs yourself, not `overlay`).
   - Write upper files with `>`/`>>` and then `chmod` correct modes (`0600` for `build.prop`, `0755` for
     `insert_modules.sh`), run `sync`, and cleanly unmount (`umount /cache`) before rebooting or running
     `exec /init`.

### Method B procedure — Context 2 (offline from ramfs shell, before SSH exists)

This is the classic flow when you came from Method A's pure `rdinit` ramfs root shell and do not yet have
SSH on a fresh unit.

#### Step B1 — Mount `mtd7` UBIFS on `/cache` in ramfs

Follow Section 7's UBIFS rules (never mount if Android `init` already mounted it; in pure `rdinit`
Android `init` has not run yet).

```sh
/sbin/busybox mkdir -p /cache /data /system
/sbin/busybox mount -t proc proc /proc 2>/dev/null
/sbin/busybox mount -t sysfs sysfs /sys 2>/dev/null
/sbin/busybox mount -t devtmpfs devtmpfs /dev 2>/dev/null
export LD_LIBRARY_PATH=/system/lib
export PATH=/sbin:/bin:/system/bin:/system/usr/bin

tr ' ' '\n' < /proc/cmdline | grep ubi
ls -l /dev/ubi*
# If /dev/ubi7_0 (or ubi0_0 for mtd7) already exists, use it; else attach:
/sbin/ubiattach /dev/ubi_ctrl -m 7 2>&1 || true
ls -l /dev/ubi*
```

Pick the volume node you just confirmed for `mtd7` (normally `/dev/ubi7_0` if kernel `ubi.mtd=7` attached
it, or `/dev/ubi0_0` if you manually attached it and `ubi0` was free):

```sh
/sbin/busybox mount -t ubifs /dev/ubi7_0 /cache   # or /dev/ubi0_0 — use YOUR confirmed node
cat /proc/mounts | grep cache
ls -la /cache
```

Confirm `.system.overlay` exists (create it with `mkdir -p` if not yet present — stock `init` also creates
it on normal boot, but on a very fresh device it may not exist yet) and mount stock squashfs `mtd4`
**read-only at `/system.ro`** so we can read pristine stock `build.prop` and `insert_modules.sh`:

```sh
/sbin/busybox mkdir -p /system.ro /system
/sbin/busybox mount -t squashfs -o ro /dev/mtdblock4 /system.ro
grep track /system.ro/build.prop
cat /system.ro/usr/bin/insert_modules.sh
```

#### Step B2 — Back up original files into persistent storage (`.data` = `/data`)

Confirm `/cache/.data` is present (and create `/cache/.data/ssh`):

```sh
ls -la /cache/.data
/sbin/busybox mkdir -p /cache/.data/ssh /cache/.system.overlay/usr/bin

# Back up merged/original insert_modules.sh to the exact project path /data/ssh/insert_modules.sh.original:
# On next normal boot /cache/.data/ssh == /data/ssh.
/sbin/busybox cp /system.ro/usr/bin/insert_modules.sh /cache/.data/ssh/insert_modules.sh.original

# Also back up any pre-existing upper overlay files into /cache/.data/ssh/ so nothing is lost:
[ -f /cache/.system.overlay/build.prop ] && /sbin/busybox cp /cache/.system.overlay/build.prop /cache/.data/ssh/build.prop.overlay.pre-harden
[ -f /cache/.system.overlay/usr/bin/insert_modules.sh ] && /sbin/busybox cp /cache/.system.overlay/usr/bin/insert_modules.sh /cache/.data/ssh/insert_modules.overlay.pre-harden
```

#### Step B3 — Generate overlay `build.prop` from YOUR OWN device's stock file (never from git)

Filter out **only** `ro.product.release.track=` lines, preserving everything else from your device's
own stock `build.prop`:

```sh
/sbin/busybox grep -v '^ro\.product\.release\.track=' /system.ro/build.prop > /cache/.system.overlay/build.prop
chmod 0600 /cache/.system.overlay/build.prop

# Verify: track line count in new overlay file MUST be 0, and file must be non-empty with normal lines:
/sbin/busybox grep -c '^ro\.product\.release\.track=' /cache/.system.overlay/build.prop
/sbin/busybox grep '^ro\.product\.' /cache/.system.overlay/build.prop
wc -l /system.ro/build.prop /cache/.system.overlay/build.prop
```

Expected: `grep -c` prints **`0`**, and the new file has **only one line fewer** than
`/system.ro/build.prop` (or the same line count if your build didn't have that property line — in which
case check what track/property string your build uses). Do not create an empty `build.prop`.

*(Why `chmod 0600`? Stock squashfs `build.prop` itself is mode `0600`, and the project overlay used `0600`.)*

#### Step B4 — Put key-only startup in place and hook `insert_modules.sh` once

You have two ways to generate the ECDSA host key and persistent files:

- **Recommended:** set up `authorized_keys` and `start_ssh.sh` with a **known-good key-only** script now
  (no `-B` needed at all on persistent storage!), then run `unlock/harden_ssh.sh` later over SSH to
  formalize backups and verify.

First generate or place an ECDSA host key into `/cache/.data/ssh/dropbear_ecdsa_host_key` (which becomes
`/data/ssh/dropbear_ecdsa_host_key` on normal boot):
- Using on-speaker generator from `/system.ro` with proper library path:
  ```sh
  LD_LIBRARY_PATH=/system.ro/lib /system.ro/usr/bin/sshd_keys -t ecdsa -s 256 -f /cache/.data/ssh/dropbear_ecdsa_host_key
  chmod 0600 /cache/.data/ssh/dropbear_ecdsa_host_key
  ```
  *(If `sshd_keys` complains about libs or preload in ramfs, run it with `/system` mounted or use PC
  `dropbearkey -t ecdsa -s 256` and transfer bytes via base64 as shown in Section 12.)*
- Verify `ls -l /cache/.data/ssh/dropbear_ecdsa_host_key` shows a non-empty file.

Create `/cache/.data/ssh/authorized_keys` with your **ECDSA public key** (`ssh-keygen -t ecdsa -b 256` on PC):
```sh
cat > /cache/.data/ssh/authorized_keys
# Paste your single 'ecdsa-sha2-nistp256 AAAA... comment' line, press Enter, then Ctrl-D.
chmod 0600 /cache/.data/ssh/authorized_keys
```

Write `/cache/.data/ssh/start_ssh.sh` (persistent script run on normal boot):
```sh
cat > /cache/.data/ssh/start_ssh.sh <<'EOF'
#!/bin/sh
# Key-only Dropbear startup for L05G (never add -B or -w).
mkdir -p /etc/dropbear
mkdir -p /.ssh
chmod 700 /.ssh
cp /data/ssh/authorized_keys /.ssh/authorized_keys
chmod 600 /.ssh/authorized_keys
# Pass stock Dropbear's stable-channel gate even if Android property store has stable-channel:
unset ANDROID_PROPERTY_WORKSPACE
/system/usr/bin/sshd -R -r /data/ssh/dropbear_ecdsa_host_key -s -p 2222 -E >> /data/ssh/dropbear.log 2>&1
EOF
chmod 0755 /cache/.data/ssh/start_ssh.sh
```

Install the startup hook into the overlay upper `insert_modules.sh` (idempotent — append once only):
```sh
# Prefer starting from any EXISTING upper copy of insert_modules.sh if one exists, otherwise copy stock:
if [ ! -f /cache/.system.overlay/usr/bin/insert_modules.sh ]; then
    /sbin/busybox cp /system.ro/usr/bin/insert_modules.sh /cache/.system.overlay/usr/bin/insert_modules.sh
fi

# Append hook only if start_ssh.sh is not already referenced:
if ! /sbin/busybox grep -q '/data/ssh/start_ssh.sh' /cache/.system.overlay/usr/bin/insert_modules.sh; then
    printf '\n# hermes-l05g SSH start hook\nsh /data/ssh/start_ssh.sh &\n' >> /cache/.system.overlay/usr/bin/insert_modules.sh
fi
chmod 0755 /cache/.system.overlay/usr/bin/insert_modules.sh
```

Verify everything before unmounting:
```sh
/sbin/busybox cat /cache/.data/ssh/start_ssh.sh
/sbin/busybox tail -5 /cache/.system.overlay/usr/bin/insert_modules.sh
/sbin/busybox ls -l /cache/.data/ssh/ /cache/.system.overlay/build.prop /cache/.system.overlay/usr/bin/insert_modules.sh
/sbin/busybox grep -c '^ro\.product\.release\.track=' /cache/.system.overlay/build.prop
sync
```

Cleanly unmount and detach before booting Android `init` normally:
```sh
umount /system.ro
umount /cache
ubidetach /dev/ubi_ctrl -m 7 2>/dev/null || true
/sbin/busybox reboot -f
# (Or power-cycle the speaker; both boot stock Android because U-Boot env was never saved.)
```

### Method B procedure — Context 1 (you already have a root shell on booted Android)

If you already have root on a **normally booted** speaker (for example through Option A1 telnet, Option A2
temporary SSH, or stock UART shell), the merged overlay paths handle copy-up for you:

1. Check mounts and paths:
   ```sh
   cat /proc/mounts | grep -E "overlay|system|cache|ubi"
   readlink -f /usr/bin/insert_modules.sh
   ls -l /system.ro/build.prop /system/build.prop
   ```
   Confirm `/system` is an `overlay` mount with `upperdir=/cache/.system.overlay` and `workdir` in `/cache`.
2. Back up before editing:
   ```sh
   mkdir -p /data/ssh
   [ -f /data/ssh/insert_modules.sh.original ] || cp /usr/bin/insert_modules.sh /data/ssh/insert_modules.sh.original
   [ -f /cache/.system.overlay/build.prop ] && cp /cache/.system.overlay/build.prop /data/ssh/build.prop.overlay.pre-harden
   ```
3. Write overlay `build.prop` **through merged `/system/build.prop`**:
   - Read pristine source from `/system.ro/build.prop` (squashfs lower mount — read-only, never modified).
     *(If `/system.ro` is not mounted on your unit, check `mount | grep system` and mount
     `mount -t squashfs -o ro /dev/mtdblock4 /mnt` at a separate mountpoint `/mnt` to get the unmodified
     lower `build.prop` — reading `/system/build.prop` would copy an already-overlaid `build.prop` that
     may have been hand-edited, which is fine on a stock unit but `/system.ro` is cleanest.)*
   - Write via temp file then `cat` into merged target (in-place write into upper via overlayfs):
     ```sh
     grep -v '^ro\.product\.release\.track=' /system.ro/build.prop > /tmp/build.prop.new
     cat /tmp/build.prop.new > /system/build.prop
     rm -f /tmp/build.prop.new
     chmod 0600 /system/build.prop
     grep -c '^ro\.product\.release\.track=' /system/build.prop
     ```
     Verify the upper file appeared and contains no track line:
     ```sh
     ls -l /cache/.system.overlay/build.prop
     grep -c '^ro\.product\.release\.track=' /cache/.system.overlay/build.prop
     ```
4. Install `start_ssh.sh`, ECDSA host key, and `authorized_keys` into `/data/ssh/` on persistent UBIFS:
   - Generate host key if missing (on booted speaker `LD_LIBRARY_PATH=/system/lib`):
     ```sh
     [ -s /data/ssh/dropbear_ecdsa_host_key ] || LD_LIBRARY_PATH=/system/lib /system/usr/bin/sshd_keys -t ecdsa -s 256 -f /data/ssh/dropbear_ecdsa_host_key
     chmod 600 /data/ssh/dropbear_ecdsa_host_key
     ```
   - Then use **`harden_ssh.sh`** (Section 11) to write key-only `start_ssh.sh`, validate keys, back up
     `insert_modules.sh` into `/data/ssh/backup-<timestamp>/`, and add the hook idempotently:
     ```sh
     sh /data/ssh/harden_ssh.sh --pubkey-file /data/ssh/my_key.pub --dry-run
     sh /data/ssh/harden_ssh.sh --pubkey-file /data/ssh/my_key.pub
     ```
5. `sync` and reboot normally (`reboot` — do not add custom `bootargs`):
   ```sh
   sync
   reboot
   ```
   On reboot, `init` reads the filtered overlay `build.prop`, populates the Android property store
   **without** `ro.product.release.track=stable-channel`, mounts `/system` with the overlay upper,
   executes `insert_modules.sh` (including our hook), starts `/data/ssh/start_ssh.sh`, and Dropbear
   listens on port 2222 with `-s`.

### Verifying Method B persisted correctly after reboot

After reboot, log in over UART (or SSH) and check:
```sh
cat /proc/mounts | grep -E "overlay| /system |cache"
ls -l /cache/.system.overlay/build.prop /cache/.system.overlay/usr/bin/insert_modules.sh /data/ssh/
getprop ro.product.release.track
ps | grep -E "sshd|dropbear"
cat /data/ssh/dropbear.log | tail -20
```
Expected:
- `overlay` mounted on `/system` with `upperdir=/cache/.system.overlay`.
- `build.prop` exists in `/cache/.system.overlay/` and `getprop ro.product.release.track` prints **empty**
  (or at least **not** `stable-channel`).
- `sshd` is running and listening on port 2222 with `-s` (and without `-B`).

---

## 10. SSH security deep dive — why stock key login failed and why `-B` is dangerous

All facts in this section are **[QEMU-VERIFIED]** against the speaker's original `dropbearmulti`
(version **2016.74**, `Dropbear SSH multi-purpose v2016.74`) together with the speaker's original
`libc_stubs.so` and libc under `qemu-arm-static`, with real OpenSSH client logins from PC — and observed
in logs on the project's rooted speaker (`OPENMASTER.1.52.40`, build `138277`). On other firmware builds,
re-verify against that build's binaries.

### 10.1 Fact 1: Stock Dropbear on the project setup ran with `-B` — passwordless root for anyone

On the project unit before hardening, SSH was started from `/usr/bin/insert_modules.sh` via
`sh /data/ssh/start_ssh.sh &`, running:

```text
/system/usr/bin/sshd -R -r /data/ssh/dropbear_ecdsa_host_key -B -p 2222 -E
```

- `-B` in Dropbear means **allow blank-password logins**.
- The server's log (`/data/ssh/dropbear.log`) showed `Auth succeeded with blank password for 'root'`.
  Every logged login was `none`/blank-password auth — **anyone on the LAN could connect to port 2222 and
  become root with no password and no key.**
- `-B` is acceptable only as a **brief, isolated-LAN bootstrap crutch** if you must gain initial remote
  access. It must never be left on a speaker on a home or office LAN.

### 10.2 Fact 2: Why `authorized_keys` in `/data/root/.ssh` or `/root/.ssh` is ignored (`libc_stubs.so`)

1. `/etc/ld.so.preload` on this firmware contains `/lib/libc_stubs.so`, which is loaded into dynamically
   linked processes (including Dropbear).
2. `libc_stubs.so` overrides `getpwnam`/`getpwuid` with its own **static 41-entry user table** (in
   `.rodata`), bypassing `/etc/passwd`.
3. Executing a probe against the stock `libc_stubs.so` in QEMU showed:
   - `getpwnam("root")` via preload returns:
     `name="root"`, `pass="x"`, `uid=0`, `gid=0`, **`dir="/"`**, `shell="/bin/sh"`.
   - Without preload, `/etc/passwd` would have yielded home directory **`/data/root`**.
4. Dropbear constructs the key path as **`"<pw_dir>/.ssh/authorized_keys"`** using `pw_dir` from
   `getpwnam`. Therefore Dropbear reads:
   - **`/.ssh/authorized_keys` ONLY.**
   - It **ignores** `/data/root/.ssh/authorized_keys` and `/root/.ssh/authorized_keys` — confirmed by
     live test logins (key only in `/data/root/.ssh` → `DENIED`; key in `/.ssh/authorized_keys` with `-B`
     removed → `Pubkey auth succeeded`).
5. **`/` is `rootfs` (ramfs, `rw`)** — so `/.ssh` is **erased on every reboot**. The persistent copy lives
   at **`/data/ssh/authorized_keys`** (on UBIFS `mtd7`), and `start_ssh.sh` copies it into
   `/.ssh/authorized_keys` at startup with exact permissions:
   - `/.ssh` → mode **`0700`**
   - `/.ssh/authorized_keys` → mode **`0600`**, owned by root.

### 10.3 Fact 3: Supported key types (`ecdsa-sha2-nistp256` is the easy winner)

Tested in QEMU with the stock binary and modern OpenSSH client:

- **`ssh-ed25519` FAILS.** This Dropbear 2016.74 build was compiled **without Ed25519 support**. Server
  logs:
  ```text
  Pubkey auth attempt with unknown algo
  ```
  Never put `ssh-ed25519` or `sk-ssh-ed25519@openssh.com` (FIDO security-key) public keys on this speaker.
- **ECDSA `ecdsa-sha2-nistp256` (`ssh-keygen -t ecdsa`, 256-bit NIST P-256 curve by default) WORKS out of
  the box** with modern OpenSSH clients — **recommended**.
- **RSA (`ssh-rsa`) works only with SHA-1 signatures** in Dropbear 2016.74. OpenSSH **8.8+** clients
  disable `ssh-rsa` (SHA-1) by default on the **client side**:
  - Without extra options, the client refuses to use the RSA key itself and closes the connection.
  - The server then logs `Exit before auth ... Exited normally` or `Error reading: Connection reset by peer`
    (the project's December 25 `dropbear-key-only.log` showed exactly these `Connection reset by peer` entries).
  - Passing client option **`-o PubkeyAcceptedAlgorithms=+ssh-rsa`** made RSA pubkey authentication
    succeed in QEMU.
  - `harden_ssh.sh` allows `ssh-rsa` only with a printed warning about `+ssh-rsa`, and recommends ECDSA.

### 10.4 Fact 4: `-B` vs `-s` vs `-w` matrix — and why `-B` fakes "key login works"

**Why `-B` hides broken keys:** an OpenSSH client **always** sends an initial `none` authentication
request first (to ask the server which authentication methods are enabled) — even when you pass
`-o PreferredAuthentications=publickey`. On a server started with `-B`, the server answers that `none`
request with **success** (`Auth succeeded with blank password`). The client therefore **never attempts
`publickey` at all**! Log lines saying `Auth succeeded with blank password` during what you thought was
a "publickey test" are proof of this trap.

Full QEMU-verified matrix (ECDSA key present in `/.ssh/authorized_keys`, RSA key also tested):

| server flags | pubkey ECDSA | pubkey RSA (client defaults) | pubkey RSA (`+ssh-rsa`) | auth `none` |
|---|---|---|---|---|
| none / `-s` | OK (when key in `/.ssh`) | DENIED | OK | DENIED |
| `-B` | OK (client uses `none` first anyway) | OK via `none` | OK via `none` | **OK (open to anyone)** |
| `-s -B` | OK | DENIED | OK | DENIED |
| `-B -s -w` | DENIED | DENIED | DENIED | DENIED |

Rules to remember:
- **Never use `-B` in a recommended/production config.**
- Use **`-s`** (disable password logins, require public key) and **never `-B`**.
- **Never use `-w`** ("disallow root logins"): `-w` blocks **publickey** login for root too (see last row
  of matrix — all `DENIED`), locking root out completely.
- To genuinely test publickey auth when unsure whether `-B` is still active, test **both**:
  1. `-o BatchMode=yes -o PreferredAuthentications=none` — **must fail** (non-zero exit, e.g.
     `Permission denied (publickey)`).
  2. `-o BatchMode=yes -i ~/.ssh/l05g_ecdsa -o IdentitiesOnly=yes -o PreferredAuthentications=publickey`
     — **must succeed** (`uid=0`).
  (`unlock/verify_ssh.py` automates both and fails overall unless (1) fails and (2) succeeds.)

### 10.5 Fact 5: The `stable-channel` gate and Android property store (precision matters here)

Inside `dropbearmulti` are the strings `ro.product.release.track`, `stable-channel`, and
`disabled on stable-channel` **[HW/QEMU-VERIFIED]**.

From read-only disassembly of the stock `dropbearmulti` and `libglibc_bridge.so` **[QEMU-VERIFIED]**:
- Dropbear calls **`property_get("ro.product.release.track", buf)`** (imported from
  `libglibc_bridge.so`), compares `buf` against `"stable-channel"`, and **if equal, prints
  `disabled on stable-channel` and calls `exit(1)` during daemon startup before listening**. It does
  this **once at process startup**, not per connection.
- **`property_get` does NOT read `/system/build.prop` from disk.** `libglibc_bridge.so` uses Android
  bionic's shared **property workspace** (`ANDROID_PROPERTY_WORKSPACE` inherited file descriptor /
  shared memory area, plus `/dev/socket/property_service` support), which Android **`init` populates
  from `build.prop` at boot**.
- Consequences — read these three bullets carefully:
  1. **Normal Android boot (Method B):** `init` reads `build.prop` early in boot and loads
     `ro.product.release.track=stable-channel` into the shared property store. Removing that line from
     **overlay `/system/build.prop` before rebooting** works because `init` then never sets it in the
     property store on that boot. **Editing `build.prop` on a running normal boot does NOT change the
     already-populated property value** — check with `getprop ro.product.release.track` and reboot.
  2. **Pure `rdinit` ramfs shell before `/init` ran:** Android `init` never initialized the property
     workspace (`ANDROID_PROPERTY_WORKSPACE` is set by Android `init` for its children, not by the
     kernel). In QEMU without an Android property area, `property_get` returned an empty string, which
     is not `stable-channel`, so **the gate passed**. On a real speaker's pure ramfs boot this is
     **expected** but **hardware-unverified end-to-end** — always verify Dropbear's log (below).
  3. **After `exec /init` (Android already booted from squashfs):** `init` has already put
     `stable-channel` into the property store. Starting Dropbear *after* that with the inherited
     property workspace will exit with `disabled on stable-channel` — editing `/system/build.prop` on disk
     afterwards will **not** help without a reboot. Instead you can start Dropbear before property area init
     **or simply start `sshd` with `ANDROID_PROPERTY_WORKSPACE` unset** (next item).
- **Bypassing the gate per-process without touching `build.prop` at all (`unset ANDROID_PROPERTY_WORKSPACE`):**
  `libglibc_bridge.so`'s `__system_properties_init` parses `ANDROID_PROPERTY_WORKSPACE` as `"<fd>,<size>"`,
  `mmap`s that shared file descriptor read-only, and checks `prop_area` magic `0x504f5250` (`"PROP"`) and
  version `0x45434f76`; when the variable is absent, `property_get` returns an empty string **[QEMU-VERIFIED]**.
  Tested in `chroot` under `qemu-arm-static` with the speaker's original `dropbearmulti`,
  `libglibc_bridge.so` and complete original `/lib` libraries, against a constructed `prop_area` containing
  `ro.product.release.track=stable-channel`:
  - with `ANDROID_PROPERTY_WORKSPACE` set to that workspace, `sshd -R -r ... -s` printed
    **`disabled on stable-channel`** and exited before binding (port refused connections);
  - with `ANDROID_PROPERTY_WORKSPACE` unset (`unset ANDROID_PROPERTY_WORKSPACE` in `start_ssh.sh`), the
    same `sshd` started normally, authenticated an **`ecdsa-sha2-nistp256` public key**, rejected
    **`none` (passwordless)** auth and rejected **`ssh-ed25519`** (`Pubkey auth attempt with unknown algo`).
  Unsetting the variable in `start_ssh.sh` affects **only** the `sshd` child process — Android's property
  workspace and `getprop` for all other services stay untouched. Both `harden_ssh.sh` and the offline
  `start_ssh.sh` snippets include this line.

**How to make Dropbear errors visible while debugging:**
- Run Dropbear in **foreground** mode on a temporary test port with `-F` (stay in foreground) and `-E`
  (log to stderr) so you see the exact exit reason immediately:
  ```sh
  unset ANDROID_PROPERTY_WORKSPACE   # pass stable-channel gate for this foreground test sshd
  /system/usr/bin/sshd -F -E -r /data/ssh/dropbear_ecdsa_host_key -s -p 2223
  ```
  (Omit `unset ANDROID_PROPERTY_WORKSPACE` if you specifically want to observe the gate block itself.)
  If blocked by the track gate it immediately prints `disabled on stable-channel`; if host keys are
  missing it prints the hostkey error directly. Press `Ctrl-C` to stop the foreground test, then start
  normally on port 2222. (Or inspect `/data/ssh/dropbear.log` / `/tmp/dropbear.log`.)

### 10.6 Fact 6: Multi-binary quirks, `-R` host keys, and generating host keys

- `/system/usr/bin/sshd` is a **symlink** to `dropbearmulti` (as are `ssh`, `scp`, `sshd_keys` — verified
  in squashfs listing). `dropbearmulti` selects which applet to run from **`argv[0]` basename** (`sshd`
  or `dropbear` for server, `ssh`/`dbclient` for client) or from `dropbearmulti <applet>` argument.
- **Key-generator applet naming quirk (verified by executing the binary in QEMU):**
  - Running `dropbearmulti dropbearkey` or invoking via an `argv[0]` symlink named `dropbearkey` **just
    prints the multi-binary usage text** — even though that usage text itself prints
    `'dropbearkey' - the key generator`! That misleading help text is why notes say "`dropbearkey`
    applet is missing".
  - The key-generator applet in Xiaomi's build **is compiled in**, but its registered dispatcher name
    is **`sshd_keys`**: invoking via the existing symlink **`/system/usr/bin/sshd_keys`** (or
    `dropbearmulti sshd_keys ...`) runs the real key generator.
  - Verified in QEMU: `/system/usr/bin/sshd_keys -t ecdsa -s 256 -f <file>` generated an ECDSA
    **`ecdsa-sha2-nistp256`** host key (`-s 256` matters — default `-t ecdsa` without `-s` generates a
    larger `nistp521` key; both are fine as ECDSA host keys, `-s 256` is fast and compact). Supported
    types listed by `sshd_keys -h`: `rsa`, `dss`, `ecdsa` (DSS/rsa default sizes vary; stick to `ecdsa`).
- **`-R` and `-r` host key behavior (QEMU-verified):**
  - `-r /path/key` tells Dropbear to use a specific host key file. **`-r` does NOT create a missing
    `-r` file**, and `-R` ("create host keys as required") **only generates keys in the default
    directory `/etc/dropbear/`**, and **only for types not explicitly specified with `-r`**.
  - If `-r /data/ssh/dropbear_ecdsa_host_key` points to a missing file or `/etc/dropbear` doesn't exist
    for `-R` fallback generation, Dropbear fails at startup/connection with errors like:
    - `Couldn't create new file /etc/dropbear/dropbear_ecdsa_host_key.tmp<PID>`
    - `Exit before auth: Couldn't read or generate hostkey ...`
  - **Always `mkdir -p /etc/dropbear`** (it's on writable ramfs `/`, so recreating on boot via
    `start_ssh.sh` works) **and** point `-r` at an **existing** host key
    (`/data/ssh/dropbear_ecdsa_host_key`, mode `0600`).
  - Ways to create `/data/ssh/dropbear_ecdsa_host_key`:
    1. On speaker (booted Android): `LD_LIBRARY_PATH=/system/lib /system/usr/bin/sshd_keys -t ecdsa -s 256 -f /data/ssh/dropbear_ecdsa_host_key`
       (or `harden_ssh.sh` does this automatically when the host key is missing!).
    2. On PC: `dropbearkey -t ecdsa -s 256 -f dropbear_ecdsa_host_key` from Debian/Ubuntu package
       **`dropbear-bin`**. Dropbear's host-key file format is **architecture-independent** (verified
       in QEMU with a Debian-generated key on the ARM binary). Copy to `/data/ssh/` mode `0600`.
  - **Never publish host private keys or client private keys.** Do not commit them anywhere.

### 10.7 Fact 7: Leave `/etc/passwd` alone (`User account 'root' is locked`)

- In project debugging logs (Dec 25), overwriting a `passwd` overlay/file with a **malformed 4-field line**
  caused Dropbear to reject login with **`User account 'root' is locked`**.
- Also `root` password changes via `passwd` are not a reliable way to secure Dropbear here:
  - `libc_stubs.so` overrides `getpwnam`/`getpwuid` with a static table (`pass="x"`, home `/`), and
  - blank-password access is controlled by Dropbear's `-B` flag, not by the `/etc/passwd` hash.
- **Recommendation:** **do not modify `/etc/passwd` or create `/etc/passwd` overlays at all.** Use
  **SSH public keys + `-s`** (never `-B`, never `-w`), restrict network reachability externally (put the
  speaker on a trusted IoT VLAN / isolated SSID, block port 2222 from untrusted networks at your router
  or access point), and never expose port 2222 to the internet. Remember the speaker has **no `iptables`**
  on stock firmware, so host-based source-IP firewalling is not available out of the box.

### 10.8 Community binary patch warning (`0x9290` etc.)

Public L09G notes (e.g. `sh4tteredd/xiaoai-patch`, directory `research/l09g`) describe patching a branch
instruction (`cbnz` → `b`) at a fixed offset (`0x9290` is cited for L09G) to skip the `stable-channel`
check.

- **Do not blindly apply L09G offsets (`0x9290` or any other), L09G partition addresses, or L09G scripts
  to L05G.** `L09G` is a **different model** with different hardware, partition layout, and builds;
  Dropbear binary builds differ between firmware versions, so a fixed byte offset can land in the middle
  of unrelated code or corrupt the binary. Even checking disassembly for an xref is per-build work.
- Our guide **never binary-patches `dropbearmulti` and never modifies squashfs**: the `build.prop` overlay
  method requires no binary patch at all and is cleanly reversible by removing one overlay file.

---

## 11. Hardening SSH to key-only ECDSA (`harden_ssh.sh` + `verify_ssh.py`)

Use `unlock/harden_ssh.sh` to switch from any working root SSH (or root shell on the speaker) to
key-only ECDSA authentication on port `2222`, safely and reversibly.

### What `harden_ssh.sh` does and guarantees

Run **on the speaker as root** (POSIX `/bin/sh` — tested with Debian `dash` and BusyBox `ash`):

1. **Public key validation (`--pubkey-file FILE` or existing `/data/ssh/authorized_keys`):**
   - Accepts `ecdsa-sha2-nistp256` (recommended).
   - Accepts `ssh-rsa` **with a loud printed warning** that it requires `-o PubkeyAcceptedAlgorithms=+ssh-rsa`
     on modern OpenSSH clients.
   - **Rejects `ssh-ed25519`** (explaining Dropbear 2016.74 lacks Ed25519 and telling you to run
     `ssh-keygen -t ecdsa`), **rejects `sk-*` FIDO/security keys**, rejects malformed base64, rejects
     blank key sets, and rejects `authorized_keys` **options prefixes** (e.g. `command="..."`) so lines
     are unambiguous. Handles CRLF line endings from Windows-edited files.
2. **Backs up before modifying anything** into **`/data/ssh/backup-<timestamp>/`** (unique directory,
   mode `0700`):
   - `/data/ssh/start_ssh.sh` (if present)
   - `/data/ssh/restart_secure.sh` (if present; also records if absent so `--revert` removes it)
   - `/data/ssh/authorized_keys` (if present; also tracked in `missing.txt` for clean revert)
   - `/usr/bin/insert_modules.sh`
3. **Host key handling:** if `/data/ssh/dropbear_ecdsa_host_key` is missing, generates it on-speaker via
   `/system/usr/bin/sshd_keys -t ecdsa -s 256` (setting `LD_LIBRARY_PATH`) and sets mode `0600`; if it
   cannot generate one, it **fails before modifying anything** and tells you how to make one with PC
   `dropbearkey` (`dropbear-bin` package). Keeps `0600` on existing host keys and `0700` on `/data/ssh`.
4. **Writes `/data/ssh/authorized_keys`** (mode `0600`) and also copies it immediately into
   **`/.ssh/authorized_keys`** (`/.ssh` mode `0700`, file `0600`) for the current boot.
   - Ensures `/etc/dropbear` exists (`mkdir -p`).
   - Never touches `/etc/passwd`.
5. **Writes hardened `/data/ssh/start_ssh.sh`** (mode `0755`) with:
   - `mkdir -p /etc/dropbear`
   - `mkdir -p /.ssh`, `chmod 700 /.ssh`
   - `cp /data/ssh/authorized_keys /.ssh/authorized_keys`, `chmod 600 /.ssh/authorized_keys`
   - `unset ANDROID_PROPERTY_WORKSPACE` (passes the stock `stable-channel` gate for this `sshd` child even
     if Android's shared property store still says `stable-channel` — see §10.5)
   - `/system/usr/bin/sshd -R -r /data/ssh/dropbear_ecdsa_host_key -s -p <PORT> -E >> /data/ssh/dropbear.log 2>&1`
   - Contains `-s` and **never** `-B` and **never** `-w`.
   - Does not `killall` inside `start_ssh.sh` itself (so invoking `start_ssh.sh` from an existing SSH
     session does not kill your own parent SSH connection — restart is handled separately and detached).
6. **Updates `insert_modules.sh` safely and idempotently:**
   - Checks `readlink -f` and prints a reminder to verify it is on the `/system` overlay (see
     `/proc/mounts` — running on real rootfs ramfs instead of overlay would not persist across reboot).
   - Appends `sh /data/ssh/start_ssh.sh &` (with a comment marker) **only if** `insert_modules.sh` does
     not already reference `/data/ssh/start_ssh.sh` — running the script 10 times never duplicates lines.
     If you previously added a manual `sh /data/ssh/start_ssh.sh &` line, it is kept as-is and still runs
     your newly hardened `start_ssh.sh`.
   - Writes via a temp file then **`cat tmp > target`** so it updates the overlay upper copy **in place**
     without replacing symlinks, inodes, or bind-mounted files. Never touches `workdir`.
7. **`--restart` (optional, never hidden):** writes `/data/ssh/restart_secure.sh` (`sleep 1; killall sshd
   2>/dev/null; sleep 1; sh .../start_ssh.sh &`) and launches it **detached** via `/sbin/busybox nohup`
   (or `nohup` fallback). Because it sleeps 1 second before killing `sshd`, the `harden_ssh.sh` command
   itself can return cleanly. **Existing SSH sessions drop during the restart.**
8. **Without `--restart` (default):** leaves the currently running `sshd` untouched and prints exact
   next-step commands. That means if old `sshd` was running with `-B`, **it is still listening until you
   restart `sshd`** — run `verify_ssh.py` only *after* restarting to verify the new `-s` settings!
9. **`--dry-run`:** validates keys and prints the planned script and changes **without modifying any
   file on disk** (including no backup directory creation and no host key creation).
10. **`--revert DIR`:** restores all backed-up files from `DIR` and removes files (`restart_secure.sh`,
    `start_ssh.sh`, or `authorized_keys`) that did not exist before hardening. Works with `--dry-run`
    too. Note `--revert` restores files on disk; a currently running `sshd` keeps running until restarted.

`ROOT` environment variable (default `""` = real root on speaker) is supported for testing against a
staging directory — normal users on the speaker leave `ROOT` unset.

### Step-by-step hardening walkthrough

#### Step 1 — Generate an ECDSA key pair on your PC

On your PC (Linux, macOS, or Windows PowerShell/OpenSSH):

```sh
ssh-keygen -t ecdsa -b 256 -f ~/.ssh/l05g_ecdsa -C "l05g-ecdsa"
```

- Do **not** use `ssh-keygen -t ed25519` (unsupported by this Dropbear 2016.74).
- If you choose a passphrase on your key (good practice), either load it into `ssh-agent` before testing
  (`eval "$(ssh-agent -s)"` then `ssh-add ~/.ssh/l05g_ecdsa`) or expect `BatchMode=yes` checks to need an
  agent — `BatchMode=yes` disables interactive passphrase prompts by design. The tools here never read
  or print private keys.

#### Step 2 — Copy `harden_ssh.sh` and your public key to the speaker (no `scp`, no SFTP)

On your PC from the repository root (streaming over `ssh` stdout/stdin — works even while server is still
temporary `-B` on a trusted LAN, or on an already key-protected session with `-i ~/.ssh/l05g_ecdsa`):

```sh
# If server is currently temporary -B on a trusted LAN (omit -i); if already key-auth add -i ~/.ssh/l05g_ecdsa:
ssh -p 2222 root@<SPEAKER_IP> 'cat > /data/ssh/harden_ssh.sh' < unlock/harden_ssh.sh
ssh -p 2222 root@<SPEAKER_IP> 'cat > /data/ssh/my_key.pub' < ~/.ssh/l05g_ecdsa.pub
```

(On Windows PowerShell `<` redirection is not supported — use **Git Bash** or **WSL** for these
commands; see Section 12.)

#### Step 3 — Run `harden_ssh.sh` on the speaker (best from UART serial or a shell you keep open)

Keep **one root session open** (a UART serial shell or an existing SSH session) that you do **not** close
until verification passes.

In that session on the speaker:

```sh
# 1. Preview — changes nothing on disk:
sh /data/ssh/harden_ssh.sh --pubkey-file /data/ssh/my_key.pub --dry-run

# 2. Install key-only config and startup hook (does not restart sshd yet):
sh /data/ssh/harden_ssh.sh --pubkey-file /data/ssh/my_key.pub

# Note the printed backup directory, e.g. /data/ssh/backup-20261228-153000
```

#### Step 4 — Restart Dropbear safely

If you are running `harden_ssh.sh` from **UART serial console** (your serial root shell is unaffected
by killing `sshd`), run:

```sh
sh /data/ssh/harden_ssh.sh --restart
```
(This runs `sh /data/ssh/harden_ssh.sh` again — re-installing the same files from the existing
`/data/ssh/authorized_keys` — and schedules the detached restart via `restart_secure.sh`. Or run
`--restart` directly in Step 3 together with `--pubkey-file` in one command.)

If you only have an SSH session open, run `sh /data/ssh/harden_ssh.sh --restart` and expect your SSH
connection to close ~1–2 seconds later — do **not** close your terminal until you have run verification
from a **second** terminal (and keep UART attached if available as an out-of-band lifeline).

#### Step 5 — Verify from a SECOND PC terminal BEFORE closing your first session

On your PC in a **second terminal**:

```sh
python3 unlock/verify_ssh.py \
  --host <SPEAKER_IP> \
  --port 2222 \
  --identity ~/.ssh/l05g_ecdsa
```

`verify_ssh.py` runs two `ssh` invocations (both with `-T -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new`):
1. `-o PreferredAuthentications=none` expecting a **non-zero** exit (`Permission denied (publickey)`).
2. `-i KEY -o IdentitiesOnly=yes -o PreferredAuthentications=publickey` running `id` expecting exit `0`
   and `uid=0` in output (configurable with `--expect-uid`).

Exit code is **0 only if none-auth is rejected AND key-auth succeeds**. It prints a clear PASS/FAIL
report for each test and never echoes key files. Options include `--user` (default `root`), `--port`,
`--identity`/`-i`, `--known-hosts`, `--strict-host-key-checking` (default `accept-new`), `--connect-timeout`
(default 5), `--expect-uid` (default 0), and `--ssh-opt` (repeatable).

Or run the equivalent two checks by hand:
```sh
# MUST FAIL (non-zero exit, "Permission denied (publickey)"):
ssh -o BatchMode=yes -o PreferredAuthentications=none -p 2222 root@<SPEAKER_IP> true

# MUST SUCCEED (prints uid=0(root) ...):
ssh -i ~/.ssh/l05g_ecdsa -o IdentitiesOnly=yes -o PreferredAuthentications=publickey -p 2222 root@<SPEAKER_IP> id
```

- **If both pass:** you now have key-only SSH on port 2222 that survives reboots via
  `insert_modules.sh`. You can close your old `-B` session and remove temporary `telnetd` if any is still
  running (`killall telnetd`).
- **If anything fails:** your original session is still open. Fix on the speaker (for example re-run
  `harden_ssh.sh` with a correct `--pubkey-file`, check `cat /data/ssh/dropbear.log`, check `ls -la /.ssh`
  and `ls -l /etc/dropbear`), or **revert** to your pre-hardening scripts:
  ```sh
  sh /data/ssh/harden_ssh.sh --revert /data/ssh/backup-<timestamp>
  ```
  then restart sshd from your open session.

Optional convenience on PC: copy `unlock/ssh_config.example`'s `Host l05g` block into `~/.ssh/config`
(with `HostName <SPEAKER_IP>`), after which `ssh l05g` and `verify_ssh.py` become effortless.

### Additional hardening layers

- `-s` + ECDSA keys removes network password guessing completely (no password auth method left to brute-force).
- Use an isolated IoT SSID/VLAN for speakers and block inbound TCP port 2222 from untrusted network
  segments at your router/access point, since the speaker has no `iptables` firewall by default.
- Never forward port 2222 on your internet router to the speaker.
- Consider `chattr +i` on critical overlay upper files only with caution — not recommended here because
  OTA/init maintenance and overlays interact with immutable files in surprising ways; stick to clean
  overlays and restricted network access.
- Run `verify_ssh.py` periodically (and after firmware updates) to catch accidental reversion to `-B`.

---

## 12. Copying files to/from the speaker (no SFTP, no `scp` by default)

Remember: **Dropbear 2016.74 on the speaker has no `sftp-server`**, and modern OpenSSH `scp` (≥ 9.0)
defaults to SFTP. Plain `scp` therefore fails against the speaker.

- **Preferred method — stream over `ssh` (`cat`):** uses only SSH exec channels and `cat` on the
  speaker. No SFTP subsystem needed, byte-exact, works with Dropbear 2016.74.

Copy a file **from PC to speaker** (Linux, macOS, WSL, Git Bash):

```sh
# Plain text/binary to a path on speaker (choose persistent /data paths for things that must survive reboot):
ssh -i ~/.ssh/l05g_ecdsa -p 2222 root@<SPEAKER_IP> 'cat > /data/ssh/my_file' < local_file

# Pipe and make executable on persistent /data (avoids FTP/SFTP and works for scripts):
ssh -i ~/.ssh/l05g_ecdsa -p 2222 root@<SPEAKER_IP> 'cat > /data/hermes/my_script.sh' < ./my_script.sh
```

Copy a file **from speaker to PC**:

```sh
ssh -i ~/.ssh/l05g_ecdsa -p 2222 root@<SPEAKER_IP> 'cat /data/ssh/dropbear.log' > dropbear-copy.log
```

**Windows PowerShell note:**
- Windows PowerShell (5.1 and default PowerShell 7 native command argument handling) does **not**
  support `<` input redirection.
- Use **Git Bash** or **WSL** for `<` redirection (recommended — also avoids CRLF/binary conversion).
- Or from PowerShell for text files use `Get-Content -Raw .\local_file | ssh -p 2222 root@<SPEAKER_IP> 'cat > /data/my_file'`
  (avoid `Get-Content` for binary files — encoding can corrupt bytes).

**Legacy `scp -O` fallback (only if you must use `scp`):**
Dropbear includes an `scp` applet (`/system/usr/bin/scp` symlink to `dropbearmulti`), so OpenSSH's
**legacy SCP protocol** can work when explicitly forced with uppercase **`-O`**:

```sh
scp -O -P 2222 -i ~/.ssh/l05g_ecdsa ./local_file root@<SPEAKER_IP>:/data/local_file
scp -O -P 2222 -i ~/.ssh/l05g_ecdsa root@<SPEAKER_IP>:/data/dropbear.log ./dropbear-copy.log
```
Notice uppercase **`-P`** is the port option for `scp` (whereas `ssh` uses lowercase `-p`). Prefer the
`ssh ... 'cat ...'` streaming form — it never depends on remote `scp` applet behavior and never writes
temp files. `backup_partitions.py` likewise streams over `ssh` stdout and never calls `scp` or SFTP.

---

## 13. OTA updates and `update_engine` — trade-offs, no hidden loops

**Factual background from the project unit:**
- `update_engine` exists on this firmware (Android/Cast OTA update engine).
- Stock OTA behavior is dangerous to a rooted overlay setup because an OTA update can:
  - rewrite `/system` or `build.prop` and restore `ro.product.release.track=stable-channel` in merged
    config or change mount/overlay behavior;
  - wipe or alter `/data`/overlay directories during factory-data wipes;
  - change partition layouts, offsets, kernel config, or `dropbearmulti` binary behavior.

**What the project itself did historically — documented openly, not hidden:**
- An early `start_ssh.sh` used by the project included a **background OTA-killer loop**:
  `( while : ; do /system/bin/killall update_engine 2>/dev/null ; /system/bin/sleep 5 ; done ) &`
  — killing `update_engine` every 5 seconds.
- **Trade-offs of that loop:** it prevents the OTA engine from completing an update, **but** it spins
  forever in the background, wakes the CPU every 5 seconds, and fights the init process tree that keeps
  trying to run OTA components.
- The project's own later logs recorded why uncontrolled OTA retries hurt stability: `process_manager`
  repeatedly spawned `update_engine`, which ran **full OTA package verification** (`PostInstall(): Verified: ...`)
  over and over. The resulting heavy CPU/IO load caused the hardware/service health check
  (`/bin/watchdog -F`, ~9 s timeout) to time out and triggered reboot loops. In other words, **both**
  letting `update_engine` loop/retry and **aggressively killing it** in tight loops had stability costs.

**What we recommend and what our tools do:**
- **`unlock/harden_ssh.sh` does NOT install any hidden OTA killer loop.** Its `start_ssh.sh` starts only
  Dropbear and exits. What runs on your speaker is completely visible in `cat /data/ssh/start_ssh.sh`.
- Avoid running stock OTA updates once rooted.
- If you also run the Hermes speaker setup (`speaker/` docs), note that the Hermes project later stopped
  stock Cast/`process_manager` startup paths via clean bind-mount masks rather than background killer
  loops — which also stopped spawning `update_engine` cleanly. See [`SPEAKER.md`](SPEAKER.md) and
  [`../speaker/README.md`](../speaker/README.md).
- If you choose to block OTA updates yourself, prefer explicit, inspectable service disabling on your
  own device, understand you take responsibility for update/compatibility trade-offs, and monitor CPU,
  memory, and `/data` disk usage on this 512 MiB RAM / small UBIFS device.
- Before ever applying any update: make fresh full MTD backups (`backup_partitions.py` + raw U-Boot
  `mtd0` dump), save copies of `/data/ssh` and `/cache/.system.overlay` off-device, and expect to re-check
  `/proc/mtd`, `insert_modules.sh`, `build.prop`, and Dropbear flags afterwards.

---

## 14. Unbrick and recovery notes

### 14.1 If you only used Method A (`rdinit` ramfs shell, never `saveenv`)

**You have not modified persistent boot configuration.** U-Boot `bootargs` were changed in RAM only:
- Unplug the 12 V power supply, wait 5–10 seconds, plug it back in (do not press keys during boot).
- U-Boot loads `bootargs` from flash environment and boots stock Android.
- `/` (including `/.ssh`, `/etc/dropbear`) is RAM and vanishes on power loss.

### 14.2 If SSH breaks after `harden_ssh.sh`

- If you kept a UART serial root shell or previous SSH session open: use it to inspect
  `cat /data/ssh/dropbear.log`, `ps | grep sshd`, `ls -la /.ssh`, `cat /.ssh/authorized_keys` and either
  fix keys or run `harden_ssh.sh --revert <backup_dir>`.
- `harden_ssh.sh` never writes `bootargs` to flash and never touches `/etc/passwd` or `mtd` devices, so
  **boot itself is not affected by `harden_ssh.sh` changes to `start_ssh.sh`** — worst case on that
  boot is SSH not listening while Android still boots normally.

### 14.3 If a Method B overlay change (`build.prop` or `insert_modules.sh`) breaks normal boot

Because we never ran `saveenv` and never wrote `/boot` (`mtd3`) or squashfs (`mtd4`), **stock kernel and
ramfs in NAND are still 100% intact**. Recovery procedure:

1. Power off speaker (unplug PSU).
2. Open UART serial at 115200 8N1, reconnect PSU, and press Enter repeatedly to get `axg_s420_v1_gva#`.
   (You do not need `setenv` first — a fresh U-Boot interrupt already has stock `bootargs` in RAM.)
3. Boot pure ramfs root shell with RAM-only bootargs:
   ```sh
   setenv bootargs ${bootargs} rdinit=/sbin/busybox -- ash -s
   run storeboot
   ```
4. Mount `/proc`, `/sys`, `/dev` and attach/mount `mtd7` UBIFS **read-write on `/cache`** (check
   `ls /dev/ubi*`; `ubiattach /dev/ubi_ctrl -m 7` only if not already attached — see Section 7):

   ```sh
   mkdir -p /cache
   /sbin/busybox mount -t ubifs /dev/ubiX_0 /cache   # replace X with confirmed node (/dev/ubi7_0 or /dev/ubi0_0)
   ls -la /cache/.system.overlay
   ```

5. Remove or neutralize the broken overlay upper files (**do not touch `.system.work`**):
   - To remove the overlay `build.prop` override so stock squashfs `build.prop` is used again:
     ```sh
     rm -f /cache/.system.overlay/build.prop
     ```
   - To remove the SSH startup hook from upper `insert_modules.sh` (or restore original):
     ```sh
     # Safest simple reset: delete the upper override so stock squashfs insert_modules.sh is used again.
     # (Only do this if you want to drop ALL custom lines in upper insert_modules.sh; on a stock unit
     # upper insert_modules.sh contains only your customizations over stock.)
     rm -f /cache/.system.overlay/usr/bin/insert_modules.sh
     ```
   - Alternatively, if you want to keep other upper changes and only revert to your backup of
     `insert_modules.sh.original`: restore its content into the upper file
     (`cat /cache/.data/ssh/insert_modules.sh.original > /cache/.system.overlay/usr/bin/insert_modules.sh`
     — adjust path for `.data` vs `/data` only after checking how UBIFS is mounted).
   - Broader last-resort overlay reset (only in ramfs with `/system` overlay NOT mounted): move the whole
     upper directory aside (`mv /cache/.system.overlay /cache/.system.overlay.disabled`) — stock `init`
     recreates a fresh empty `.system.overlay` upperdir on next boot, discarding all `/system` overlay
     customizations while leaving lower squashfs untouched.
6. Flush and unmount cleanly, then reboot into normal Android:
   ```sh
   sync
   umount /cache
   ubidetach /dev/ubi_ctrl -m 7 2>/dev/null || true
   /sbin/busybox reboot -f
   ```
   (Or simply unplug and replug the 12 V power supply after `sync`.)

   > **Why `reboot -f` / power-cycle instead of `run storeboot` here?**
   > After step 3 (`run storeboot`) you are running inside the Linux kernel's ramfs shell — you are no
   > longer at the U-Boot prompt, so `run storeboot` cannot be run until a reboot brings you back to
   > U-Boot. Because NAND `bootargs` were never saved with `saveenv`, rebooting starts U-Boot with its
   > original stock `bootargs` in RAM and boots normal stock Android with the cleaned overlay.

### 14.4 Last-resort NAND flashing — why it is deliberately NOT scripted here

- This repository **never runs `nand write`, `nand erase`, `flash`, or `saveenv`** automatically, and
  `serial_console.py` refuses them by default.
- Restoring `mtd0` from a raw `read.raw` backup (which includes OOB bytes) is **not** compatible with a
  plain `nand write` (which expects ECC to be computed for data-area-only buffers and writes pages
  linearly). Writing raw+OOB data with the wrong command corrupts page alignment and ECC and **permanently
  bricks the bootloader**.
- If `mtd0` (boot ROM → BL1/BL2 chain) is corrupted, UART console goes completely silent (no `GXG:BL1`,
  no U-Boot prompt) and recovery requires **hardware programmers / USB burning modes and exact board
  flash layout knowledge** — beyond safe scripting in this project.
- This is why **Method A (RAM-only) comes first**, why backups (`mtd0` raw+OOB and full MTD dumps) come
  before any persistent overlay edits, and why overlay recovery in Section 14.3 is sufficient for every
  change described in this guide.

---

## 15. Credits, licenses, and related community projects

This repository's original code in `unlock/` (Python tools and `harden_ssh.sh`) is part of this
project (MIT — see repository `LICENSE`). Proprietary Xiaomi/Google firmware files are **not**
redistributed here.

We credit and link the following community projects whose **public** notes and research helped orient
L05G/L09G rooting and hardware understanding. Their scripts/code were **used strictly as read-only
references and are not copied into this repository** (respecting GPL-3.0 and MIT boundaries):

- **`duhow/xiaoai-patch` (GPL-3.0)** — <https://github.com/duhow/xiaoai-patch>
  - Broad community resource on rooting Xiaomi XiaoAI smart speakers, patching workflows, and
    documenting speaker models. Public issue [#38](https://github.com/duhow/xiaoai-patch/issues/38)
    documents L05G/AS05G UART test points TP63/TP65 (pinout comment by *ktkd*, 2022-11-03).
- **`sh4tteredd/xiaoai-patch` (GPL-3.0, fork)** — <https://github.com/sh4tteredd/xiaoai-patch>
  - Includes `research/l09g` notes (`hardware-uart-usb.md`, `ssh-and-backup.md`, `ssh-from-virgin.md`,
    `system.md`) on L09G UART root via `bootargs`/`rdinit`, overlay `build.prop` method for the
    `stable-channel` gate, and L09G backup/SSH approaches.
- **`cotofledo/l09g-cortana` (MIT)** — <https://github.com/cotofledo/l09g-cortana>
  - Documents L09G root/SSH approaches and running alternate software on Xiaomi speaker hardware.

### L09G vs L05G — do not mix instructions between models

- `L09G` and `L05G` are **different speaker models** with **different partition layouts, offsets,
  hardware peripherals, and firmware binaries**.
- Do **not** apply L09G MTD offsets/addresses, L09G `bootargs` partitions, or the L09G Dropbear binary
  patch offset (`0x9290`) to an L05G. On L05G, always read `/proc/mtd` and `printenv` from your own
  device and use the `build.prop` overlay method (no binary patching).
- L09G also has different board peripherals (community notes mention an MSP430 button MCU on I²C whose
  BSL read can wipe the MCU — a risk documented for L09G hardware, not L05G). Never poke unknown I²C
  devices or bootloaders based on notes for a different model.
