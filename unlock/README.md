# Unlocking, Backup, and SSH Hardening Tools (`unlock/`)

Tools for safely gaining root on a Xiaomi Mi Smart Speaker Lite (`L05G`, board `axg_s420_v1_gva`),
backing up its flash partitions, and replacing insecure passwordless SSH with key-only ECDSA
authentication.

**Full step-by-step guide: [docs/UNLOCKING.md](../docs/UNLOCKING.md)**
(Annotated PCB photo reference: [board-testpoints.jpg](../docs/images/board-testpoints.jpg))

**No opening the case at all?** On verified stock build `1.52.272222` there is also a
**Wi-Fi-only software root** tool in [`wifi/`](wifi/) that installs persistent **key-only** ECDSA Dropbear
on port `2222` (never `-B`, no NAND writes, no `saveenv`, no factory reset) and survives OS reboots — see
**[`docs/UNLOCKING-WIFI.md`](../docs/UNLOCKING-WIFI.md)**. Once key-only root SSH works (by Wi-Fi or UART),
all backup/hardening tools below run over SSH on port `2222` with `--identity`.

## What each file does

| File | Where it runs | Purpose |
|---|---|---|
| `wifi/` (`l05g_root.py` etc.) | PC (Python 3 + `pip install -r wifi/requirements.txt`, OpenSSH `ssh`/`ssh-keygen`, `arm-linux-gnueabihf-gcc`) | Wi-Fi-only software root for verified build `1.52.272222` (DashCast URL load → V8 `CVE-2021-30599` → `UL` OOB browser ASLR leak → `QuicTransport` `CVE-2021-38002` UAF → ROP → `net_mgr` root): persistent key-only ECDSA Dropbear `-s` on port `2222`, `--attempts` retry, build preflight, verified clean rollback (`uninstall --yes` / `--rollback`). Full guide: [`docs/UNLOCKING-WIFI.md`](../docs/UNLOCKING-WIFI.md) |
| `serial_console.py` | PC (Linux/macOS/Windows, Python 3 + `pyserial`) | UART/U-Boot console bridge, automated `send`, non-persistent `enter-ramfs` root shell, CRC-verified chunked U-Boot `md.b`/`md` RAM dumps (`md-dump`) |
| `uboot_md.py` | PC (pure Python, stdlib only) | Strict parser for U-Boot `md` and `md.b` hex dumps (handles little-endian word order of `md`, address contiguity, ASCII trailers, CRC32) |
| `backup_partitions.py` | PC (Python 3 + OpenSSH `ssh` client) | Read-only MTD data-area partition backups streamed over `ssh` stdout (no SFTP/`scp` needed), size + SHA-256/MD5 verification, `manifest.json` |
| `harden_ssh.sh` | Speaker (POSIX `/bin/sh` / BusyBox `ash`, as root) | Installs key-only Dropbear startup (`-s`, **no** blank-password flag), `/.ssh/authorized_keys` copy from persistent `/data/ssh`, `stable-channel` bypass (`unset ANDROID_PROPERTY_WORKSPACE`), idempotent overlay startup hook, backups + `--revert` |
| `verify_ssh.py` | PC (Python 3 + OpenSSH `ssh` client) | Two-test verification: passwordless (`none`) auth MUST fail, and `ecdsa-sha2-nistp256` publickey auth MUST succeed with `uid=0` |
| `ssh_config.example` | PC (`~/.ssh/config` snippet) | Example client SSH configuration for port 2222 and ECDSA key |

## Non-negotiable safety rules

1. **Never run `saveenv` (or `env save`).** `serial_console.py` hard-blocks both in every
   case/whitespace form with **no override flag**. Keeping bootargs changes in RAM only means
   a simple power cycle always restores stock boot behavior.
2. **Never write or erase NAND from U-Boot during normal procedures.** `nand write`,
   `nand erase`, `flash`, etc. are blocked by default. Normal unlocking never flashes
   `bootloader` (`mtd0`), `boot` (`mtd3`), or `system` (`mtd4`).
3. **Back up before modifying anything persistent.** Keep a raw U-Boot `mtd0` dump (with OOB)
   and Linux MTD dumps `mtd0`–`mtd7` on an offline drive.
4. **Backups are private and device-specific.** `mtd6` (`factory`) holds Wi-Fi calibration,
   MAC addresses, and factory keys; `mtd7` (`data`) and `/cache` hold Wi-Fi passwords, account
   tokens, and personal data. **Never upload backups publicly** and **never flash another
   speaker's `mtd6` onto your speaker**.
5. **Only 3.3 V UART, and never connect VCC.** Adapter TX → `TP63`, adapter RX → `TP65`,
   GND ↔ GND. Power the speaker from its own 12 V PSU only. 5 V adapters can damage SoC pins.
6. **Default stock Dropbear on the project unit used `-B` (blank-password root login).**
   Anyone on the LAN could log in as root. After gaining access, run `harden_ssh.sh` to switch
   to key-only `-s` and always verify with `verify_ssh.py` in a **second** terminal before
   closing your original root session.
7. **Never edit `/etc/passwd` or overlayfs `workdir`.** `libc_stubs.so` overrides `getpwnam`
   anyway (root's home is `/`, so keys must be in `/.ssh/authorized_keys` on the current boot),
   and malformed `passwd` lines cause `User account 'root' is locked`.

## Quick smoke test without hardware

Unit tests run entirely with mocks, synthetic serial streams, fake `ssh` executables, and
temporary `ROOT` directories — they never touch a real speaker or network:

```sh
python3 -m pytest unlock/tests/ -p no:cacheprovider
```
